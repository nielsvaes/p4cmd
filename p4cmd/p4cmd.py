import contextlib
import io
import os
import marshal
import subprocess
import socket
import tempfile
import warnings
from pprint import pformat

import logging

from . import p4errors
from .p4file import P4File, Status
from .utils import split_list_into_strings_of_length, convert_to_list, decode_dictionaries, validate_not_empty

_log = logging.getLogger(__name__)

MAX_CMD_LEN = 8190
MAX_ARG_LEN = 8000  # max length of args string when combined, close to max, but leaving some extra margin


def _run_command(command, cwd, input=None, stderr=None, check=False):
    """
    Run a shell command and return what it wrote to stdout, once it has exited.

    The output goes to a temporary file rather than a pipe. Reading a pipe until it closes waits for every
    process holding its write end, not just the command: on Windows, a process that something else in this
    process starts at the same moment with handle inheritance (e.g. a host application starting a server on
    another thread) inherits the write end and keeps it open, so the read never ends. The file is read once
    the command has exited, whoever else holds it.

    stdin is NUL, or a temporary file holding ``input``: the parent's stdin isn't duplicated (OSError
    WinError 50 in non-interactive sessions, see #13), and a command asking for input it wasn't given gets
    none instead of waiting for it.

    :param input: *bytes* for the command's stdin, e.g. the form for ``p4 change -i``
    :param stderr: as for subprocess.Popen: None leaves it as it is, subprocess.STDOUT adds it to the output
    :param check: *bool* if True, a non-zero exit status raises subprocess.CalledProcessError with the
        output, like subprocess.check_output
    """
    with contextlib.ExitStack() as files:
        stdin = subprocess.DEVNULL
        if input is not None:
            stdin = files.enter_context(tempfile.TemporaryFile())
            stdin.write(input)
            stdin.seek(0)
        output = files.enter_context(tempfile.TemporaryFile())
        with subprocess.Popen(command, stdin=stdin, stdout=output, stderr=stderr, shell=True, cwd=cwd) as process:
            returncode = process.wait()
        output.seek(0)
        data = output.read()
    if check and returncode:
        raise subprocess.CalledProcessError(returncode, command, output=data)
    return data


# P4PORT's transport prefixes. `rsh:` runs a command instead of naming a host.
P4PORT_PROTOCOLS = {"tcp", "tcp4", "tcp6", "tcp46", "tcp64", "ssl", "ssl4", "ssl6", "ssl46", "ssl64"}


def _p4port_address(p4port):
    """
    The host and port a P4PORT connects to: ("perforce.example.com", 1666) for "ssl64:perforce.example.com:1666",
    ("localhost", 1666) for "1666", ("::1", 1666) for "tcp6:[::1]:1666". None when it doesn't name a host and
    port, like "rsh:p4d -r /depot -i".
    """
    p4port = p4port.strip()
    protocol, _, address = p4port.partition(":")
    if protocol.lower() == "rsh":
        return None
    if protocol.lower() not in P4PORT_PROTOCOLS:
        address = p4port
    host, _, port = address.rpartition(":")
    if not port.isdigit():
        return None
    return host.strip("[]") or "localhost", int(port)


class P4Client(object):
    def __init__(self, perforce_root, user=None, client=None, server=None, silent=None, max_parallel_connections=4,
                 max_wait=None):
        """
        Make a new P4Client

        :param perforce_root: *string* root of your Perforce workspace. This would also be where your .p4config file is
        :param user: *string* P4USER, if None will be tried to be found automatically
        :param client: *string* P4CLIENT, if None will be tried to be found automatically
        :param server: *string* P4PORT, if None will be tried to be found automatically. Give the P4PORT p4 itself
        uses (from the environment or .p4config): p4 isn't given this one, but run_cmd() checks that it can reach it
        and doesn't run p4 when it can't
        :param max_parallel_connections: *int* max number of connections to use while syncing/submitting. This requires
        the server to have net.parallel.max and net parallel.threads to be > 1
        :param max_wait: *int* seconds of silence from the server after which p4 gives up on a command, see
        set_max_wait(). None (default) sets no limit
        :param silent: *deprecated* — no-op. To quiet output, configure the ``p4cmd`` logger, e.g.
        ``logging.getLogger("p4cmd").setLevel(logging.CRITICAL)``.
        """
        if silent is not None:
            warnings.warn(
                "`silent` is deprecated and has no effect; configure the `p4cmd` logger "
                "instead, e.g. `logging.getLogger('p4cmd').setLevel(logging.CRITICAL)`.",
                DeprecationWarning,
                stacklevel=2,
            )

        self.perforce_root = perforce_root

        self.max_parallel_connections = max_parallel_connections
        self.set_max_wait(max_wait)
        self.user = user
        self.client = client
        self.server = server

        if not self.__p4config_exists():
            _log.warning("No .p4config file found in %s!" % self.perforce_root)

        if user is None:
            self.user = self.get_p4_setting("P4USER")
            if self.user is None:
                raise p4errors.WorkSpaceError("Could not find P4USER")
        # P4PORT before P4CLIENT: finding the client can run `p4 clients`, and run_cmd() checks P4PORT first
        if server is None:
            self.server = self.get_p4_setting("P4PORT")
            if self.server is None:
                raise p4errors.WorkSpaceError("Could not find P4PORT")
        if client is None:
            self.client = self.find_p4_client()
            if self.client is None:
                raise p4errors.WorkSpaceError("Could not find P4CLIENT")

        # `p4 where` comes back empty when the client cannot talk to the
        # server -- most commonly an expired ticket. Indexing [0] blindly
        # turned that into a bare `IndexError: list index out of range`,
        # which tells the caller nothing. Callers that reconstruct a
        # P4Client to recover a dropped connection need to be able to tell
        # "log in again" apart from a genuine bug.
        depot_paths = self.get_depot_paths([self.perforce_root])
        if not depot_paths:
            raise p4errors.WorkSpaceError(
                "Could not resolve the depot root for %s. The server may be "
                "unreachable, or your Perforce ticket may have expired -- try "
                "`p4 login`." % self.perforce_root
            )
        self.depot_root = depot_paths[0]

    @classmethod
    def from_env(cls, *args, **kwargs):
        """
        In case the P4ROOT environment string exists, calling this function will return a P4Client with its root set
        to P4ROOT

        :param user: *string* P4USER, if None will tried to be found automatically
        :param client: *string* P4CLIENT, if None will tried to be found automatically
        :return: P4Client
        """
        root_folder = os.environ.get("P4ROOT", "")
        return cls(root_folder, *args, **kwargs)

    def set_perforce_root(self, root):
        """
        Set the root of the perforce commands. This is important so it can use the proper .p4config file for the cmds
        """
        self.perforce_root = root

        if not self.perforce_root:
            raise p4errors.WorkSpaceError(f"self.perforce_root (value: {self.perforce_root}) is not set!")

    def set_max_parallel_connections(self, value):
        """
        Set the number of maximum parallel connections to use for sync/submit. Default class value is 4

        :param value: *int*
        :return:
        """
        self.max_parallel_connections = value

    def set_max_wait(self, seconds):
        """
        Give up on a p4 command once the server has sent nothing for this many seconds, by passing ``-vnet.maxwait``
        to every command. It counts silence, not total time, so pick a generous value, like 300 (see the README).

        :param seconds: *int* from 1 to 2147483647, or *None* for no limit
        :return:
        :raises ValueError: for anything else
        """
        # Outside this range p4 reads the value as no limit, or wraps it around
        if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 2147483647):
            raise ValueError(f"max_wait must be a whole number of seconds from 1 to 2147483647, or None: got {seconds!r}")
        self.max_wait = seconds

    def run_cmd(self, cmd, args=None, file_list=None, marshal_output=True, online_check=True, raise_on_errors=False, **kwargs):
        """
        Reads the output stream of the command and returns it as a list of dicts.

        :param cmd: *string* p4 command like "change", "reopen", "move"
        :param args: *list* of string arguments like ["-c", "27277"]
        :param file_list: *list* of string arguments like ["//depot/folder/file.atom", "D:/Games/Whatever.fbx]
        :param marshal_output: *bool* when True (default), passes ``-G`` so p4 emits Python marshal-format
            output that we parse into dicts, and also passes ``-u <user> -c <client>`` for identity. Set to
            False for commands that don't honor ``-G`` (notably ``p4 set``, which only reads local settings)
            or when user/client haven't been resolved yet — output is then returned verbatim under the
            ``raw_output`` key.
        :param online_check: *bool* if True (default), first checks that the server is reachable with
            ``host_online()``. When it isn't, p4 isn't run: this returns an empty list, as p4 itself would
            once its own connection attempt timed out, or raises p4errors.ServerOffline with raise_on_errors.
        :return: *list* of dictionaries with either the marshaled returns of the command or dictionaries with the
        raw output of the command
        """
        # Backwards compat: the old name `use_global_options` was misleading — it sounded like a master
        # switch for p4's global-option family, when it really just toggles `-G` (marshal output) plus the
        # bundled `-u`/`-c` identity flags. Renamed to `marshal_output` to point at the actual consequence
        # (the parsing path); old kwarg kept as a deprecated alias.
        if "use_global_options" in kwargs:
            warnings.warn(
                "`use_global_options` is deprecated; use `marshal_output` instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            marshal_output = kwargs.pop("use_global_options")
        if kwargs:
            raise TypeError(f"run_cmd() got unexpected keyword arguments: {list(kwargs)}")

        if not self.perforce_root:
            raise p4errors.WorkSpaceError(f"self.perforce_root (value: {self.perforce_root}) is not set!")

        if args is None:
            args = []
        if file_list is None:
            file_list = []

        if online_check and not self.host_online():
            # p4 would only fail the same way after waiting out its own connection timeout (about 21 s on
            # Windows): `p4 -G` writes nothing to stdout when it can't connect. host_online() logged why.
            if raise_on_errors:
                raise p4errors.ServerOffline(f"Can't connect to {self.server}")
            return []

        file_list = [f'"{f}"' for f in file_list]

        # build arg and file strings within the max size
        clamped_arg_list = split_list_into_strings_of_length(args, max_length=MAX_ARG_LEN)
        clamped_file_list = split_list_into_strings_of_length(file_list, max_length=MAX_ARG_LEN)

        dict_list = []
        for clamped_arg in clamped_arg_list:
            for clamped_files in clamped_file_list:
                if marshal_output:
                    command = f"{self.__p4_prefix()} -G -u {self.user} -c {self.client} {cmd} {clamped_arg} {clamped_files}"
                else:
                    command = f"{self.__p4_prefix()} {cmd} {clamped_arg} {clamped_files}"

                if len(command) > MAX_CMD_LEN:
                    # This shouldn't happen, but just in case the command prefix end up really long
                    _log.warning(
                        f"Command length: {format(len(command))} exceeds MAX_CMD_LEN {MAX_CMD_LEN} on command: {command}")

                output = _run_command(command, self.perforce_root)
                if not marshal_output:
                    # Without -G, p4 emits plain text (and `p4 set` ignores -G even when passed),
                    # so marshal.load is guaranteed to fail. Use the output as it is — no second
                    # subprocess, which in non-interactive sessions hit OSError(WinError 50) on
                    # DuplicateHandle in the old check_output fallback.
                    dict_list.append({
                        "command": command,
                        "code": "raw",
                        "raw_output": output,
                    })
                else:
                    stream = io.BytesIO(output)
                    parsed = []
                    try:
                        while True:
                            parsed.append(marshal.load(stream))
                    except EOFError:
                        dict_list.extend(parsed)
                    except ValueError as error:
                        # Output that isn't all marshaled dicts is returned whole, as one raw entry,
                        # without the dicts read before the error (they're in it). It's the output
                        # already read: running p4 again would repeat a sync or submit. With -G, p4
                        # reports its errors on stdout, so this is all it said.
                        dict_list.append({
                            "command": command,
                            "code": "raw",
                            "error": str(error),
                            "raw_output": output,
                        })

        # Check for error dicts in the results
        errors = [d for d in dict_list if d.get(b"code") == b"error" or d.get("code") == "error"]
        if errors:
            messages = []
            for e in errors:
                msg = e.get(b"data") or e.get("data") or e.get(b"error") or e.get("error") or "unknown error"
                if isinstance(msg, bytes):
                    msg = msg.decode("utf-8", errors="replace")
                messages.append(msg.strip())
            for msg in messages:
                _log.warning(f"p4 {cmd}: {msg}")
            if raise_on_errors:
                raise p4errors.P4CommandError(cmd, messages)

        return dict_list

    def __replace_description_in_template(self, template, new_description):
        """
        Parses a p4 changelist template into sections, replaces the Description
        field with new_description (tab-indented), and returns the modified template.
        """
        formatted_description = "\n".join(f"\t{line}" for line in new_description.split("\n"))

        sections = []
        current_section = []
        current_field = None
        for line in template.split("\n"):
            if line.strip() and ":" in line and not line.startswith("\t"):
                if current_field:
                    sections.append((current_field, current_section))
                current_field = line.split(":", 1)[0].strip()
                current_section = [line]
            else:
                current_section.append(line)
        if current_field:
            sections.append((current_field, current_section))

        new_output = []
        for field, section_lines in sections:
            if field == "Description":
                new_output.append(section_lines[0])
                new_output.append(formatted_description)
            else:
                new_output.extend(section_lines)

        return "\n".join(new_output)

    def get_ticket_expiration(self):
        """
        Get the time in seconds when the current authentication ticket will expire

        :return: *int* seconds until authentication ticket expires or *None*
        :raises p4errors.ServerOffline: if the server is unreachable
        """
        if not self.host_online():
            raise p4errors.ServerOffline(f"Can't connect to {self.server}")
        # Checked just above: a second check that failed would leave no result to read
        result = self.run_cmd("login", args=["-s"], online_check=False)
        info_dict = result[0]
        expiration_seconds = self.__get_dict_value(info_dict, "TicketExpiration", None)
        if expiration_seconds is not None:
            return int(expiration_seconds)
        return None

    def get_p4_setting(self, setting):
        """
        Gets a Perforce setting

        :param setting: *string*
        :return: setting value. In case a bad marshal object is returned and the function can't find the settings,
        the entire info dictionary from Perforce is returned
        """
        try:
            # skipping the online check for setting commands
            info_dict = self.run_cmd("set", [setting], marshal_output=False, online_check=False)[0]
        except Exception as e:
            raise p4errors.WorkSpaceError("Unable to find setting %s" % setting) from e

        raw_output = self.__get_dict_value(info_dict, "raw_output", None)

        if raw_output is not None:
            if raw_output == b"":
                return None
            if isinstance(raw_output, bytes):
                raw_output = raw_output.decode("utf-8")
            parts = raw_output.split("=", 1)
            if len(parts) < 2:
                return None
            raw_output = parts[1].split(" ")[0].rstrip()

            if raw_output == "none":
                return None
            return raw_output

    def find_p4_client(self):
        """
        Uses the current P4CLIENT if set, or otherwise gets the first available workspace
        """
        client = self.get_p4_setting("P4CLIENT")
        if client is None:
            workspaces = self.get_all_workspaces()
            return workspaces[0] if workspaces else None
        return client

    def find_p4_port(self):
        """
        Returns the Perforce server this client connects to

        :return: *string*
        """
        return self.get_p4_setting("P4PORT")

    def set_workspace(self, workspace):
        """
        Chooses a workspace to be used in calls with this P4Client instance
        """
        workspaces = self.get_all_workspaces()
        if workspace in workspaces:
            self.client = workspace
        else:
            raise p4errors.WorkSpaceError("Tried to set a workspace/client({}) that did not exist".format(workspace))

    @validate_not_empty
    def files_to_p4files(self, file_list, allow_invalid_files=False):
        """
        Turns a list of files into P4File objects. If the Perforce server can't be reached, returns a list of P4Files
        that have their local path set and their status set to UNKNOWN

        :param file_list: *list* of file paths
        :param allow_invalid_files: *bool* if set to False, this function will skip any files that are deleted or
        marked for delete
        :return: *list* P4Files
        """
        file_list = convert_to_list(file_list)

        if self.host_online():
            fstat_output = self.run_cmd("fstat", args=["-Ol"], file_list=file_list, online_check=False)
            p4files = self.fstat_to_p4_files(fstat_output, allow_invalid_files=allow_invalid_files)
            return p4files
        else:
            p4files = []
            for file_path in file_list:
                perforce_file = P4File()
                perforce_file.local_file_path = file_path
                perforce_file._status_override = Status.UNKNOWN
                perforce_file.raw_data = "HOST OFFLINE"
                p4files.append(perforce_file)
            return p4files

    @validate_not_empty
    def folder_to_p4files(self, folder, include_subfolders=True, allow_invalid_files=False, specific_file_filter=""):
        """
        Returns all the files in a folder as a list of P4File objects. Uses the files_to_p4files function if the host
        is offline

        :param folder: *string*
        :param include_subfolders: *bool*
        :param allow_invalid_files:  *bool* if set to False, this function will skip any files that are deleted or
        marked for delte
        :param specific_file_filter: *string* will only return files that have this specific string in it. Can be used
        for file extensions or just part of the file
        :return: *list* P4Files
        """

        folder = folder.rstrip(r"/")
        folder = folder.rstrip(r"\\")

        if self.host_online():
            if include_subfolders:
                if specific_file_filter:
                    folder = folder + f"/.../*{specific_file_filter}*"
                else:
                    folder = folder + "/..."
            else:
                if specific_file_filter:
                    folder = folder + f"/*{specific_file_filter}*"
                else:
                    folder = folder + "/*"

            fstat_output = self.run_cmd("fstat", args=["-Ol"], file_list=[folder], online_check=False)
            p4files = self.fstat_to_p4_files(fstat_output, allow_invalid_files=allow_invalid_files)
            return p4files

        else:
            if include_subfolders:
                all_files = []
                for root, dirs, files in os.walk(folder):
                    for file_name in [f for f in files if specific_file_filter in f]:
                        complete_file_path = os.path.join(root, file_name)
                        if not complete_file_path in all_files:
                            all_files.append(complete_file_path)
            else:
                all_files = [os.path.join(folder, file) for file in os.listdir(folder) if
                             os.path.isfile(os.path.join(folder, file)) and specific_file_filter in file]

            return self.files_to_p4files(all_files)

    def make_new_changelist(self, description):
        """
        Makes a new numbered changelist

        :param description: *string* description of the changelist
        :return: *int* changelist number, or *None* if the output is unexpected
        :raises p4errors.ServerOffline: if the server is unreachable
        """
        if not self.host_online():
            raise p4errors.ServerOffline(f"Can't connect to {self.server}")

        template = _run_command(
            f'{self.__p4_prefix()} -u {self.user} -c {self.client} --field "Files=" change -o',
            self.perforce_root,
            stderr=subprocess.STDOUT,
            check=True).decode()

        modified = self.__replace_description_in_template(template, description)

        output = _run_command(
            f"{self.__p4_prefix()} -u {self.user} -c {self.client} change -i",
            self.perforce_root,
            input=modified.encode(),
            stderr=subprocess.STDOUT,
            check=True).decode()

        parts = output.split(" ")
        if len(parts) < 2:
            _log.error(f"Unexpected output from p4 change: {output!r}")
            return None
        try:
            return int(parts[1])
        except ValueError:
            _log.error(f"Could not parse changelist number from: {output!r}")
            return None

    def changelist_exists(self, changelist):
        """
        Returns true if the changelist number exists

        :param changelist: *str* or *int* changelist number or description
        :return: *bool*
        """
        if isinstance(changelist, int):
            if changelist in self.get_pending_changelists():
                return True
            return False
        else:
            changelist = str(changelist)
            changelists = self.get_pending_changelists(description_filter=changelist, perfect_match_only=True,
                                                       case_sensitive=True)
            # get_pending_changelists always appends "default", so a real match requires len > 1
            if len(changelists) > 1:
                return True
            return False

    def update_changelist_description(self, changelist, new_description):
        """
        Updates the description of an existing changelist.
    
        :param changelist: *string* or *int* changelist number
        :param new_description: *string* new description for the changelist
        :return: *bool* True if successful, False otherwise
        """

        # ... not super elegant, but it works
        try:
            changelist = self.__ensure_changelist(changelist)

            template = _run_command(
                f'{self.__p4_prefix()} -u {self.user} -c {self.client} change -o {changelist}',
                self.perforce_root,
                check=True).decode()

            modified = self.__replace_description_in_template(template, new_description)

            _run_command(
                f'{self.__p4_prefix()} -u {self.user} -c {self.client} change -i',
                self.perforce_root,
                input=modified.encode(),
                check=True)

            return True
        except subprocess.CalledProcessError as e:
            _log.error(f"Failed to update changelist description: {e}")
            return False
        except OSError as e:
            _log.error(f"Failed to update changelist description: {e}")
            return False

    @validate_not_empty
    def move_files_to_changelist(self, file_list, changelist="default"):
        """
        Moves the files in file_list to a changelist. Makes a new changelist if the given one doesn't exist.

        :param file_list: *list* of file paths
        :param changelist: *string* or *int* changelist description or changelist number
        :return: *list* of info dictionaries
        """
        file_list = convert_to_list(file_list)
        changelist = self.__ensure_changelist(changelist)
        info_dicts = self.run_cmd("reopen", args=["-c", changelist], file_list=file_list)
        return info_dicts

    def combine_changelists(self, source_changelists, target_changelist):
        """
        Moves all the files from the source_changelists to the target_changelist

        :param source_changelists: *list* source changelists that will be emptied
        :param target_changelist: *string* or *int* changelist that will hold all the files
        empty after moving the files
        :return: *list* of info dictionaries
        """
        target_changelist = self.__ensure_changelist(target_changelist)
        files_to_move = []
        for source_cl in source_changelists:
            source_cl = self.__ensure_changelist(source_cl)
            files_to_move.extend(self.get_files_in_changelist(source_cl))

        result = self.move_files_to_changelist(files_to_move, target_changelist)
        return result

    def rename_file(self, old_file_path, new_file_path, changelist="default"):
        """
        P4 move-renames a file

        :param old_file_path: *string*
        :param new_file_path: *string*
        :param changelist:  *string* or *int* changelist number or description. Will be made if it doesn't exist.
        :return: *bool*
        """
        changelist = self.__ensure_changelist(changelist)

        info_dict = self.run_cmd("move", args=["-c", str(changelist)], file_list=[old_file_path, new_file_path])[0]
        if self.__get_dict_value(info_dict, "code") != "error":
            return True
        return False

    def copy_file(self, original_file_path, copied_file_path, changelist="default"):
        """
        P4 copy-renames a file

        :param original_file_path: *string*
        :param copied_file_path: *string*
        :param changelist:  *string* or *int* changelist number or description. Will be made if it doesn't exist.
        :return: *bool*
        """
        changelist = self.__ensure_changelist(changelist)

        info_dict = \
        self.run_cmd("copy", args=["-c", str(changelist)], file_list=[original_file_path, copied_file_path])[0]
        if self.__get_dict_value(info_dict, "code") != "error":
            return True
        return False

    @validate_not_empty
    def revert_files(self, file_list, unchanged_only=False):
        """
        Reverts files in file_list

        :param file_list: *list* files
        :param unchanged_only: *bool*
        :return: *list* of info dictionaries
        """
        file_list = convert_to_list(file_list)
        if unchanged_only:
            info_dicts = self.run_cmd("revert", ["-a"], file_list=file_list)
        else:
            info_dicts = self.run_cmd("revert", file_list=file_list)

        return info_dicts

    @staticmethod
    def _normalize_folder(folder):
        """Normalizes a folder path for use in P4 recursive operations"""
        return folder.replace("\\", "/").rstrip("/") + "/..."

    @validate_not_empty
    def revert_folders(self, folder_list, unchanged_only=False):
        """
        Recursively reverts complete folders

        :param folder_list: *list* folder paths
        :param unchanged_only: *bool*
        :return: *list* of info dicts
        """
        folder_list = convert_to_list(folder_list)
        cleaned_folder_list = [self._normalize_folder(f) for f in folder_list]

        if unchanged_only:
            info_dicts = self.run_cmd("revert", ["-a"], file_list=cleaned_folder_list)
        else:
            info_dicts = self.run_cmd("revert", args=[], file_list=cleaned_folder_list)
        return info_dicts

    def revert_changelist(self, unchanged_only=False, changelist="default"):
        """
        Reverts all files in a given changelist
        :param changelist: string or int value
        :param unchanged_only: *bool*
        """
        changelist = self.__ensure_changelist(changelist)
        if unchanged_only:
            return self.run_cmd("revert", args=["-a", "-c", changelist])
        else:
            return self.run_cmd("revert", args=["-c", changelist, "//..."])

    def submit_changelist(self, changelist, revert_unchanged_files=True):
        """
        Submits a changelist

        :param changelist: string or int value.
        :param revert_unchanged_files: *bool* does what it says on the box
        :return:
        """
        changelist = self.__ensure_changelist(changelist)

        if revert_unchanged_files:
            self.revert_changelist(unchanged_only=True, changelist=changelist)

        info_dicts = self.run_cmd("submit",
                                  args=["-c", changelist, "--parallel", f"threads={self.max_parallel_connections}"])
        return info_dicts

    @validate_not_empty
    def sync_folders(self, folder_list):
        """
        Recursively syncs complete folders

        :param folder_list: *list* folder paths
        :return: *list* of info dicts
        """
        folder_list = convert_to_list(folder_list)
        cleaned_folder_list = [self._normalize_folder(f) for f in folder_list]

        info_dicts = self.run_cmd("sync", args=["--parallel", f"threads={self.max_parallel_connections}"],
                                  file_list=cleaned_folder_list)
        return info_dicts

    @validate_not_empty
    def sync_files(self, file_list, revision=-1, verify=True, force=False):
        """
        Syncs files

        :param file_list: *list*
        :param verify: *bool* if true, checks that file synced files exist on disk. Throws a warning if they don't
        This could happen when a synced file is deleted locally
        :param revision: *int* if -1, get latest, else get revision number
        :param force: *bool* force sync
        :return: *list* of info dicts
        """
        file_list = convert_to_list(file_list)
        if revision != -1:
            verify = False
            file_list = [f"{path}#{revision}" for path in file_list]

        initial_arg_list = ["-f", "--parallel", f"threads={self.max_parallel_connections}"] if force else ["--parallel",
                                                                                                           f"threads={self.max_parallel_connections}"]
        info_dicts = self.run_cmd("sync", args=initial_arg_list, file_list=file_list)

        if verify:
            # Files p4 itself deleted on this sync are EXPECTED to be absent from
            # disk — don't warn for them. Normalize paths so platform-specific
            # quirks (slash direction, case on Windows) don't cause false misses.
            def _norm(p):
                return os.path.normcase(os.path.normpath(p))

            deleted_locals = {
                _norm(self.__get_dict_value(d, "clientFile"))
                for d in info_dicts
                if self.__get_dict_value(d, "action") == "deleted"
                and self.__get_dict_value(d, "clientFile") is not None
            }

            local_file_paths = self.get_local_paths(file_list)
            for local_file_path in local_file_paths:
                if local_file_path is None:
                    continue
                if _norm(local_file_path) in deleted_locals:
                    continue
                if not os.path.isfile(local_file_path):
                    _log.warning(f"File didn't exist after syncing, try force syncing it instead: {local_file_path}")

        return info_dicts

    def _build_reconcile_args(self, changelist, add, edit, delete):
        """Builds the args list for a reconcile command. Returns None if nothing is enabled."""
        if not add and not edit and not delete:
            return None
        args = ["-c", changelist]
        if not (add and edit and delete):
            if add:
                args.append("-a")
            if edit:
                args.append("-e")
            if delete:
                args.append("-d")
        return args

    @validate_not_empty
    def reconcile_offline_files(self, file_list, add=True, edit=True, delete=True, changelist="default"):
        """
        Adds, opens for edit or delete any files that were changed outside Perforce

        :param file_list: *list* of local files
        :param add: *bool* if True, adds new files
        :param edit: *bool* if True, opens modified files for edit
        :param delete: *bool* if True, marks deleted files for delete
        :param changelist: string or int value
        :return: *list* of info dicts
        """
        file_list = convert_to_list(file_list)
        changelist = self.__ensure_changelist(changelist)
        args = self._build_reconcile_args(changelist, add, edit, delete)
        if args is None:
            return []
        return self.run_cmd("reconcile", args=args, file_list=file_list)

    @validate_not_empty
    def reconcile_offline_folders(self, folder_list, add=True, edit=True, delete=True, changelist="default"):
        """
        Adds, opens for edit or delete any files in the rootfolder + subfolders that were changed outside Perforce

        :param folder_list: *list* folders
        :param add: *bool* if True, adds new files
        :param edit: *bool* if True, opens modified files for edit
        :param delete: *bool* if True, marks deleted files for delete
        :param changelist: string or int value
        :return: *list* of info dicts
        """
        folder_list = convert_to_list(folder_list)
        cleaned_folder_list = [self._normalize_folder(f) for f in folder_list]
        changelist = self.__ensure_changelist(changelist)
        args = self._build_reconcile_args(changelist, add, edit, delete)
        if args is None:
            return []
        return self.run_cmd("reconcile", args=args, file_list=cleaned_folder_list)

    @validate_not_empty
    def delete_files(self, file_list, changelist="default"):
        """
        Marks files for delete

        :param file_list: *list*
        :param changelist: *string* or *int* changelist number
        :return: *list* of info dictionaries
        """
        file_list = convert_to_list(file_list)
        changelist = self.__ensure_changelist(changelist)

        info_dicts = self.run_cmd("delete", args=["-c", changelist], file_list=file_list)
        return info_dicts

    def delete_changelist(self, changelist, perfect_match_only=False, case_sensitive=False, delete_shelved_files=False,
                          obliterate=False):
        """
        Deletes a changelist via changelist number or description. Will fail if any files are checked out or shelved files exist.
        The default changelist is never deleted, reverted or unshelved.
        :param changelist: *int* or *bytes*: the number of one of your pending changelists. *string*: if it's the
                           number of one of your pending changelists, that changelist; otherwise every pending
                           changelist whose description matches it (so a description made of digits still works)
        :param perfect_match_only: *bool* only delete if there's a perfect match of the changelist description
        :param case_sensitive: *bool*
        :param delete_shelved_files: *bool* If True, will delete all shelved files and then delete the CL.
        :param obliterate: *bool* If True, will revert all files, deleted shelved files and then delete the CL
        :raises ValueError: if ``changelist`` is empty, which as a description would match every changelist
        :raises p4errors.P4cmdError: if an *int* or *bytes* isn't one of your pending changelists, checked before
                                     reverting
        :raises p4errors.P4CommandError: if p4 fails to delete a changelist
        """
        is_number = isinstance(changelist, (int, bytes))
        if isinstance(changelist, bytes):
            changelist = changelist.decode()
        text = str(changelist).strip()
        if not text:
            raise ValueError("No changelist given: an empty description would delete every pending changelist")

        info_dicts = []
        if text.isdecimal() and int(text) in self.get_pending_changelists(include_default=False):
            cl_nums = [int(text)]
        elif is_number:
            raise p4errors.P4cmdError(f"Changelist {changelist} isn't one of your pending changelists")
        else:
            cl_nums = self.get_pending_changelists(changelist, perfect_match_only, case_sensitive,
                                                   include_default=False)
        for cl in cl_nums:
            # revert all files, then make sure shelved files are also deleted
            if obliterate:
                info_dicts.append(self.revert_changelist(changelist=cl))
                delete_shelved_files = True

            if delete_shelved_files:
                info_dicts.append(self.delete_shelf(cl))

            info_dicts.append(self.run_cmd('change', args=['-d', cl], raise_on_errors=True))
        return info_dicts

    def get_shelved_files(self):
        """
        Returns a list that holds other lists where index 0 is the depot path of the shelved file and index 1
        is the number of the changelist this file is in

        :return:
        """
        files_and_cl = []
        changelists = self.get_pending_changelists(include_default=False)
        if not changelists:
            return files_and_cl
        info_dicts = self.run_cmd("describe", args=["-S", " ".join("%s" % cl for cl in changelists)])
        for info_dict in info_dicts:
            for key in info_dict.keys():
                if b"depotFile" in key:
                    depot_file = self.__get_dict_value(info_dict, key)
                    changelist = int(self.__get_dict_value(info_dict, "change"))
                    files_and_cl.append([depot_file, changelist])

        return files_and_cl

    @validate_not_empty
    def shelve_files(self, changelist, file_list=None, revert_after_shelve=False, force=False):
        """
        Shelves files in a changelist. If no files are specified, shelves all files in the changelist.
    
        :param changelist: *string* or *int* changelist number or description
        :param file_list: *list* or *None* list of files to shelve. If None, shelves all files in the changelist
        :param revert_after_shelve: *bool* if True, reverts the files after shelving them
        :param force: *bool* if True, forces the shelving operation even if files are already shelved
        :return: *list* of info dictionaries
        """
        changelist = self.__ensure_changelist(changelist)

        # if no files specified, get all files in the changelist
        if file_list is None:
            file_list = self.get_files_in_changelist(changelist)
        else:
            file_list = convert_to_list(file_list)

        # if there are no files to shelve, return empty list
        if not file_list:
            _log.warning(f"No files to shelve in changelist {changelist}")
            return []

        # iuild args list based on options
        args = ["-c", str(changelist)]
        if force:
            args.append("-f")

        # run the shelve command
        info_dicts = self.run_cmd("shelve", args=args, file_list=file_list)

        # revert files if requested
        if revert_after_shelve and file_list:
            revert_info_dicts = self.revert_files(file_list)
            # add revert info to the return data
            info_dicts.extend(revert_info_dicts)

        return info_dicts

    def unshelve_files(self, changelist, file_list=None, target_changelist="default", force=False,
                       delete_shelved_files=False):
        """
        Unshelves files from a shelved changelist. If no files are specified, unshelves all files.
    
        :param changelist: *string* or *int* source changelist number containing shelved files
        :param file_list: *list* or *None* list of files to unshelve. If None, unshelves all files
        :param target_changelist: *string* or *int* target changelist to unshelve files into
        :param force: *bool* if True, forces the unshelve operation even if files are already opened
        :param delete_shelved_files: *bool* if True, deletes the shelved files after unshelving them
        :return: *list* of info dictionaries
        """
        source_changelist = self.__ensure_changelist(changelist)
        target_changelist = self.__ensure_changelist(target_changelist)

        # build the arguments list
        args = []

        # add force flag if requested
        if force:
            args.append("-f")

        # add source changelist (required)
        args.extend(["-s", str(source_changelist)])

        # add target changelist if specified and not default
        if target_changelist != "default":
            args.extend(["-c", str(target_changelist)])

        # prepare file list if provided
        if file_list is not None:
            file_list = convert_to_list(file_list)
        else:
            file_list = []

        # run the unshelve command
        info_dicts = self.run_cmd("unshelve", args=args, file_list=file_list)

        has_error = any(
            self.__get_dict_value(d, "code") == "error" for d in info_dicts
        )

        # delete shelved files if requested and unshelve was successful
        if delete_shelved_files and not has_error:
            delete_args = ["-d", "-c", str(source_changelist)]
            delete_info_dicts = self.run_cmd("shelve", args=delete_args, file_list=file_list)
            info_dicts.extend(delete_info_dicts)

        return info_dicts

    def delete_shelf(self, changelist):
        """
        Deletes all shelved files in a changelist without deleting the changelist itself.
        
        :param changelist: *string* or *int* changelist number
        :return: *list* of info dictionaries
        """
        try:
            # Ensure the changelist exists and is a number
            changelist = self.__ensure_changelist(changelist)

            # Don't allow deleting shelves from the default changelist
            if changelist == "default":
                _log.error("Cannot delete shelved files from the default changelist")
                return [{"code": "error", "data": "Cannot delete shelved files from the default changelist"}]

            # Check if the changelist has shelved files
            has_shelved_files = False
            info_dicts = self.run_cmd("describe", args=["-S", str(changelist)])
            for info_dict in info_dicts:
                for key in info_dict.keys():
                    if b"depotFile" in key:
                        has_shelved_files = True
                        break
                if has_shelved_files:
                    break

            if not has_shelved_files:
                _log.warning(f"No shelved files found in changelist {changelist}")
                return [{"code": "info", "data": f"No shelved files found in changelist {changelist}"}]

            # Delete all shelved files in the changelist
            info_dicts = self.run_cmd("shelve", args=["-d", "-c", str(changelist)])
            return info_dicts

        except subprocess.CalledProcessError as e:
            _log.error(f"Failed to delete shelved files: {e}")
            return [{"code": "error", "data": str(e)}]
        except OSError as e:
            _log.error(f"Failed to delete shelved files: {e}")
            return [{"code": "error", "data": str(e)}]

    @validate_not_empty
    def add_or_edit_folders(self, folders, include_subfolders=True, changelist="default"):
        """
        Marks a folder for add or edit

        :param folders: *list* or *string*
        :param include_subfolders: *bool*
        :param changelist: *string* or *int* changelist number or description. Will be made if it doesn't exist.*string* or *int* changelist number
        """
        folders = convert_to_list(folders)

        all_files = []
        for folder in folders:
            if include_subfolders:
                for root, dirs, files in os.walk(folder):
                    for file_name in files:
                        complete_file_path = os.path.join(root, file_name)
                        if complete_file_path not in all_files:
                            all_files.append(complete_file_path)
            else:
                all_files.extend([os.path.join(folder, file) for file in os.listdir(folder) if
                                  os.path.isfile(os.path.join(folder, file))])

        return self.add_or_edit_files(all_files, changelist=changelist)

    @validate_not_empty
    def add_or_edit_files(self, file_list, changelist="default", reopen=False):
        """
        Marks the files in file_list for add if they are new, or edit if they are already versioned

        :param file_list: *list* (ideally)
        :param changelist: *string* or *int* changelist number or description. Will be made if it doesn't exist.*string* or *int* changelist number
        :param reopen: *bool* also move files that are already open in another changelist to changelist. By default
        they stay where they are
        :return: *list* of info dictionaries
        """
        file_list = convert_to_list(file_list)

        files_for_add = []
        files_for_checkout = []
        files_for_reopen = []
        all_info_dicts = []

        p4files = self.files_to_p4files(file_list, allow_invalid_files=True)
        for p4file in p4files:
            if p4file.is_checked_out():
                if reopen:
                    files_for_reopen.append(p4file.depot_file_path)
                continue
            if p4file.is_local_only():
                files_for_add.append(p4file.local_file_path)
            elif p4file.depot_file_path is not None:
                files_for_checkout.append(p4file.depot_file_path)

        if files_for_add:
            all_info_dicts.extend(self.add_files(files_for_add, changelist=changelist))

        if files_for_checkout:
            all_info_dicts.extend(self.edit_files(files_for_checkout, changelist=changelist))

        if files_for_reopen:
            all_info_dicts.extend(self.move_files_to_changelist(files_for_reopen, changelist=changelist))

        return all_info_dicts

    def get_changelist_for_file(self, depot_path):
        """
        Returns the number of the changelist the file is in, or -1 if the file isn't in any changelist

        :param depot_path: *string* depot_path of the file
        :return: *int* number of changelist
        """
        info_dicts = self.run_cmd("opened", args=["-a", "-u", self.user])
        for info_dict in info_dicts:
            if depot_path == self.__get_dict_value(info_dict, "depotFile"):
                return int(self.__get_dict_value(info_dict, "change"))
        return -1

    @validate_not_empty
    def edit_files(self, file_list, changelist="default"):
        """
        Marks the files in file_list for edit

        :param file_list: *list*
        :param changelist: *string* or *int* changelist number or description. Will be made if it doesn't exist.
        :return: *list* of info dictionaries
        """
        file_list = convert_to_list(file_list)
        changelist = self.__ensure_changelist(changelist)

        info_dicts = self.run_cmd("edit", args=["-c", changelist], file_list=file_list)
        return info_dicts

    @validate_not_empty
    def add_files(self, file_list, changelist="default"):
        """
        Marks the files in file_list for add
        :param file_list: *list*
        :param changelist:  *string* or *int* changelist number or description. Will be made if it doesn't exist.
        :return: *list* of info dictionaries
        """
        file_list = convert_to_list(file_list)
        changelist = self.__ensure_changelist(changelist)

        info_dicts = self.run_cmd("add", args=["-c", changelist], file_list=file_list)
        return info_dicts

    def get_files_in_changelist(self, changelist="default"):
        """
        Returns the depot paths of all the files in the changelist

        :param changelist: *string* or *int* changelist number
        :return: *list* of depot paths
        """
        changelist = self.__ensure_changelist(changelist)
        depot_paths = []

        info_dicts = self.run_cmd("opened", args=["-c", changelist])
        for info_dict in info_dicts:
            depot_file = self.__get_dict_value(info_dict, "depotFile")
            if depot_file:
                depot_paths.append(depot_file)

        return depot_paths

    def get_all_files_in_all_changelists(self):
        """
        Does what it says on the box

        :return: *list*
        """
        depot_paths = []

        info_dicts = self.run_cmd("opened")
        for info_dict in info_dicts:
            depot_file = self.__get_dict_value(info_dict, "depotFile")
            if depot_file:
                depot_paths.append(depot_file)

        return depot_paths

    def get_pending_changelists(self, description_filter="", perfect_match_only=False, case_sensitive=False,
                                descriptions=False, include_default=True):
        """
        Returns all the pending change lists, filtered on the changelist description

        :param description_filter: *string* to filter changelist descriptions
        :param perfect_match_only: *bool* if True, will only return CLs with the exact matching filter
        :param case_sensitive: *bool*
        :param descriptions: *bool* if set to True, will return the changelist description instead of the changelist number
        :param include_default: *bool* if True (default), "default" is appended to the list, whatever the filter
        :return: *list* with changelist numbers as ints
        :raises p4errors.ServerOffline: if the server is unreachable
        :raises p4errors.P4CommandError: if p4 reports an error, like an expired login
        """
        # Raises rather than returning no changelists: "couldn't ask" isn't "there are none", and
        # get_or_make_changelist() would make a second changelist with the same description
        info_dicts = self.run_cmd("changes", args=["-l", "-s", "pending", "-u", self.user, "-c", self.client],
                                  raise_on_errors=True)
        changelists = []
        description_filter = str(description_filter).rstrip("\n")
        if not case_sensitive:
            description_filter = description_filter.lower()

        for info_dict in info_dicts:
            desc_value = self.__get_dict_value(info_dict, "desc")
            if desc_value is None:
                raise p4errors.P4cmdError("desc key missing in changelist response")
            cl_description = desc_value.rstrip("\n")

            if not cl_description:
                _log.warning(f"The CL description is empty in this return object!\n{pformat(info_dict)}")

            if not case_sensitive:
                cl_description = cl_description.lower()

            # no filter means just add all the changelists
            if description_filter == "":
                changelists.append([self.__get_dict_value(info_dict, "change"), cl_description])
            # else, apply filters
            else:
                if perfect_match_only:
                    if description_filter == cl_description:
                        changelists.append([self.__get_dict_value(info_dict, "change"), cl_description])
                else:
                    if description_filter in cl_description:
                        changelists.append([self.__get_dict_value(info_dict, "change"), cl_description])

        if descriptions:
            return_list = [pair[1] for pair in changelists]
        else:
            return_list = [int(pair[0]) for pair in changelists]
        if include_default:
            return_list.append("default")
        return return_list

    def get_or_make_changelist(self, changelist_description, case_sensitive=False):
        """
        Returns a changelist based on the description. Makes one if it doesn't exist

        :param changelist_description: *string*
        :param case_sensitive: *bool*
        :return: *int* changelist number
        :raises p4errors.ServerOffline: if the server is unreachable
        """
        if not isinstance(changelist_description, str):
            return "default"

        if changelist_description == "default":
            return "default"

        changelists = self.get_pending_changelists(
            description_filter=changelist_description,
            perfect_match_only=True,
            case_sensitive=case_sensitive,
        )

        if len(changelists) > 1:  # > 1 because "default" is always appended
            return changelists[0]
        else:
            return self.make_new_changelist(description=changelist_description)

    def get_all_workspaces(self):
        """
        Returns a list of all workspaces that belong to this user
        """
        info_dicts = self.run_cmd("clients", args=["-u", self.user])
        workspaces = []

        for info_dict in info_dicts:
            workspace = self.__get_dict_value(info_dict, "client")
            workspaces.append(workspace)

        return workspaces

    @validate_not_empty
    def get_depot_paths(self, paths):
        """
        Returns the depot path of the given files or folders, based on the client

        :param paths: *list* of file paths
        :return: *list* of depot paths
        """
        updated_paths = []
        for path in paths:
            path = path.replace("\\", "/")
            path = path.rstrip("/")
            if os.path.isdir(path):
                path += "/..."
            updated_paths.append(path)

        info_dicts = self.run_cmd("where", updated_paths)
        depot_paths = [
            self.__get_dict_value(info, "depotFile").rstrip("/...")
            for info in info_dicts
            if self.__get_dict_value(info, "depotFile") is not None
        ]
        return depot_paths

    @validate_not_empty
    def get_local_paths(self, paths):
        """
        Returns the local path of the given files or folders, based on the client

        :param paths: *list* of file paths
        :return: *list* of depot paths
        """

        # strip out revision specifier from paths
        no_rev_paths = []
        for path in paths:
            path_without_ext, path_ext = os.path.splitext(path)
            if "#" in path_ext:
                path_ext = path_ext.split("#")[0]
            no_rev_paths.append("{}{}".format(path_without_ext, path_ext))

        info_dicts = self.run_cmd("where", file_list=no_rev_paths)
        local_paths = [
            self.__get_dict_value(info, "path")
            for info in info_dicts
            if self.__get_dict_value(info, "path") is not None
        ]
        return local_paths

    @validate_not_empty
    def get_history(self, paths):
        """
        Returns changes for the given paths

        :param paths: *list* of file paths
        :return: *list* of change info
        """
        info_dicts = []
        for path in paths:
            info_dicts.extend(self.run_cmd("changes", args=["-l", path]))

        info_dicts = decode_dictionaries(info_dicts)
        return info_dicts

    def host_online(self, timeout=2.0):
        """
        Checks if the host for this client is online, by opening a TCP connection to the host and port in
        P4PORT. True when P4PORT doesn't name a host and port (``rsh:``), so commands still run and p4 itself
        reports whether it can connect.

        :return: *bool*
        """
        address = _p4port_address(self.server)
        if address is None:
            return True
        host, port = address

        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except socket.timeout:
            _log.warning(f"Connection to {host} on port {port} timed out after {timeout} seconds")
            return False
        except ConnectionRefusedError:
            _log.warning(f"Connection to {host} on port {port} refused to connect, is the server still up?")
            return False
        except OSError as e:
            _log.warning(f"oserror: {e.strerror or e}")
            return False

    def __p4_prefix(self):
        """
        The start of every p4 command line: ``p4`` and the global options set on this client.

        :return: *string*
        """
        if self.max_wait is None:
            return "p4"
        return f"p4 -vnet.maxwait={self.max_wait}"

    def __ensure_changelist(self, changelist):
        """
        Ensures the given changelist exists. Either returns the changelist you've provided or it'll make a new one

        :param changelist: *string* with cl description or *int* cl number
        :return:
        """
        if changelist is None:
            return "default"
        if isinstance(changelist, str):
            try:
                return int(changelist)
            except (ValueError, TypeError):
                pass
            changelist = self.get_or_make_changelist(changelist)
        elif isinstance(changelist, (bytes, float)):
            return int(changelist)
        elif isinstance(changelist, int):
            return changelist

        return changelist

    def __get_dict_value(self, dictionary, key, default_value=None):
        """
        Gets a value from a P4 marshaled output dictionary. P4's marshaled output uses bytes for keys and values,
        so this handles encoding/decoding transparently.

        :param dictionary: *dict* dictionary from where to get the info
        :param key: *string* key you want the value of
        :param default_value: default value to return in case the key doesn't exist
        :return:
        """
        encoded_key = key.encode() if isinstance(key, str) else key
        value = dictionary.get(encoded_key)
        if value is None:
            str_key = key if isinstance(key, str) else key.decode()
            value = dictionary.get(str_key, default_value)
        if isinstance(value, bytes):
            try:
                return value.decode()
            except UnicodeDecodeError:
                return value
        return value if value is not None else default_value

    def fstat_to_p4_files(self, fstat_output_list, allow_invalid_files=False):
        """
        Turns the output of the fstat command into a list of P4File objects

        :param fstat_output_list: *list* of info dictionaries generated by the fstat command
        :param allow_invalid_files: *bool* if set to False, this function will skip any files that are deleted or
        marked for delete
        :return:
        """
        p4files = []
        p4_client = self.client or self.find_p4_client()
        for file_dict in fstat_output_list:
            p4file = P4File()
            p4file.depot_file_path = self.__get_dict_value(file_dict, "depotFile")
            p4file.local_file_path = self.__get_dict_value(file_dict, "clientFile")

            # For untracked files, fstat returns an error dict with the path in "data"
            if p4file.local_file_path is None:
                data = self.__get_dict_value(file_dict, "data") or ""
                if " - " in data:
                    p4file.local_file_path = data.rsplit(" - ", 1)[0].strip()
            p4file.have_revision = self.__get_dict_value(file_dict, "haveRev")
            p4file.head_revision = self.__get_dict_value(file_dict, "headRev")
            p4file.last_submit_time = self.__get_dict_value(file_dict, "headTime")
            p4file.action = self.__get_dict_value(file_dict, "action")
            p4file.head_action = self.__get_dict_value(file_dict, "headAction")
            p4file.raw_data = str(file_dict)
            p4file.file_size = self.__get_dict_value(file_dict, "fileSize")

            opened_by = []
            for key in file_dict.keys():
                if b"otherOpen" in key and key != b"otherOpen":
                    opened_by.append(self.__get_dict_value(file_dict, key))
                if b"actionOwner" in key:
                    value = self.__get_dict_value(file_dict, key)
                    if isinstance(value, bytes):
                        value = value.decode()
                    opened_by.append(f"{value}@{p4_client}")

            p4file.checked_out_by = opened_by
            if allow_invalid_files or (p4file.is_valid() and not p4file.is_deleted() and not p4file.is_moved_deleted()):
                p4files.append(p4file)

        return p4files

    def __p4config_exists(self):
        """
        Travels up the chain of parent folders trying to find a .p4config file.
        https://stackoverflow.com/questions/37427683/python-search-for-a-file-in-current-directory-and-all-its-parents

        :return: *bool*
        """
        if not self.perforce_root:
            raise p4errors.WorkSpaceError(f"self.perforce_root (value: {self.perforce_root}) is not set!")

        starting_dir = self.perforce_root
        last_dir = ""
        current_dir = starting_dir

        while last_dir != current_dir:
            if os.path.exists(current_dir):
                if ".p4config" in os.listdir(current_dir):
                    _log.info(".p4config found in %s" % current_dir)
                    self.perforce_root = current_dir
                    return True

            last_dir = current_dir
            current_dir = os.path.dirname(last_dir)
        return False


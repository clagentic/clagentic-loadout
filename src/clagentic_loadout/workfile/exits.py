"""workfile.exits -- the exit codes of ``clagentic-loadout workfile``.

The range 160-169 is this verb's own. No child-process code is passed through.

  0    ok
  1    usage error: the arguments, a key or name, a life, or the file to put
  160  no file is kept under that key and name, or it has ended
  161  the file does not fit in the store; nothing was written
  162  the store cannot be used
  163  the user config file or its ``workfiles`` section is invalid
  164  the file named by ``--out`` could not be created
"""

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NOT_FOUND = 160
EXIT_FULL = 161
EXIT_STORE = 162
EXIT_CONFIG = 163
EXIT_OUT_FILE = 164

"""config_show.exits -- the exit codes of the `config` verbs, in one place.

The range 80-89 is the config family's; 80 and 81 belong to `rules`.
"""

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_CONFIG_INVALID = 82
EXIT_SECTION_NOT_FOUND = 83
EXIT_CHECK_CHANGED = 84
EXIT_IDENTITY_INVALID = 85
EXIT_WRITE_FAILED = 86

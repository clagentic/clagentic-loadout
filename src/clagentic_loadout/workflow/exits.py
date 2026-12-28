"""workflow.exits -- the exit codes of ``clagentic-loadout workflow-dispatch``.

The range 150-159 is this verb's own. No child-process code is passed through.

  0    ok: the host accepted the request
  1    usage error
  150  starting workflows is not enabled for this repository; no credential was
       resolved and no request was made (the same holds for 151-153 and 155)
  151  the list does not name the workflow, or not with this ref
  152  the list is malformed or the config file cannot be read
  153  the origin of the checkout is not a github.com repository
  154  no credential could be resolved for the caller's role
  155  --caller does not match the attested invoking identity
  156  the host answered 403: the credential may not start workflows
  157  any other host answer, or none
"""

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NOT_ENABLED = 150
EXIT_NOT_LISTED = 151
EXIT_ALLOWLIST_INVALID = 152
EXIT_ORIGIN_REFUSED = 153
EXIT_TOKEN_FETCH_FAILED = 154
EXIT_CALLER_INVOKER_MISMATCH = 155
EXIT_FORBIDDEN = 156
EXIT_HOST_ERROR = 157

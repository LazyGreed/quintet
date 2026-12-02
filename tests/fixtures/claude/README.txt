Provenance of the Claude stream-json fixtures (one JSON record per line, as `claude -p --output-format stream-json --verbose` emits).

auth_failure.real.jsonl   RECORDED from the real claude 2.1.332 binary with an empty (logged-out) config dir. No model call was made.
                          Shows the quirk: result.subtype is "success" while is_error is true.
*.synthetic.jsonl         HAND-WRITTEN from the documented SDK message types (SDKSystemMessage, SDKAssistantMessage, SDKResultMessage).
                          They were NOT recorded from a live model session; field names such as api_retry.error_status and the
                          can_use_tool control_request are taken from docs and are unverified against the live binary.

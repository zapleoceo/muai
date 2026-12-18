# Executor passport admission

`PassportRequired` is the public refusal raised by an opted-in Room task admission gate when the current authenticated executor has no approved passport. It never echoes the submitted token, instance handle or metadata. An executor must first bind an instance and session, supply a registration v2 passport, acknowledge the current rules for the current epoch and pass the readiness check. The flag is off by default, and the gate does not by itself restrict Room reads. See [the Office panel and rollout notes](office-panel.md).

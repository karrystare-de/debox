"""The worker: `python -m debox.worker` runs one ticket inside a runtime.

Main starts it in a runtime's environment, sends it one ticket over stdin and reads one
result back over stdout (`debox.runtime.channel`). See `__main__` and the runtimes spec,
"The worker: running one ticket". `--self-test` imports every installed feature's packages
and prints their versions instead (`storage.env_check`).
"""

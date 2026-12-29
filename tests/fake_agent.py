#!/usr/bin/env python3
"""Fake agent for the tests: acts on keywords in the prompt, uses no network."""
import os
import subprocess
import sys
import time

output = sys.argv[1]
prompt = sys.argv[2] if len(sys.argv) > 2 else sys.stdin.buffer.read().decode("utf-8")
if "EDIT" in prompt:
    open("new.txt", "w").write("hello\n")
if "COMMIT" in prompt:
    subprocess.run("git add -A && git -c user.name=a -c user.email=a@a commit -qm own", shell=True, check=True)
if "NOISE" in prompt:
    sys.stdout.write("x" * 5_000_000)
    sys.stdout.flush()
if "ENV" in prompt:
    open(output + ".env", "w").write("\n".join(os.environ))
if "SPAWN" in prompt:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(output + ".child", "w").write(str(child.pid))
if "SLEEP" in prompt:
    time.sleep(1.5 if "SHORT" in prompt else 60)
if "FAIL" in prompt:
    sys.exit(3)
open(output, "w", encoding="utf-8").write(f"secret={os.environ.get('MCP_SECRET')} readonly={'READ-ONLY' in prompt} last={prompt.splitlines()[-1]}")

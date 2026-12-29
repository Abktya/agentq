#!/usr/bin/env python3
"""Fake agent for the tests: acts on keywords in the prompt, uses no network."""
import os
import subprocess
import sys
import time

prompt, output = sys.argv[1], sys.argv[2]
if "EDIT" in prompt:
    open("new.txt", "w").write("hello\n")
if "COMMIT" in prompt:
    subprocess.run("git add -A && git -c user.name=a -c user.email=a@a commit -qm own", shell=True, check=True)
if "SLEEP" in prompt:
    time.sleep(1.5 if "SHORT" in prompt else 60)
if "FAIL" in prompt:
    sys.exit(3)
open(output, "w").write(f"secret={os.environ.get('MCP_SECRET')} readonly={'READ-ONLY' in prompt}")

"""T139 hosted-install fixture: a Python script called from a run: step."""
import subprocess
import sys

subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"])

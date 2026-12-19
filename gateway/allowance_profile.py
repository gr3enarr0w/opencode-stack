"""Apply an explicitly configured allowance guard to a generated profile."""
import json
import os
from pathlib import Path
import sys

from allowance_admission import load_policy, profile_config

if __name__ == '__main__':
    _, policies = load_policy(os.environ['OPENCODE_ALLOWANCE_POLICY'])
    result = profile_config(json.loads(Path(sys.argv[1]).read_text()), policies)
    Path(sys.argv[2]).write_text(json.dumps(result, indent=2) + '\n')

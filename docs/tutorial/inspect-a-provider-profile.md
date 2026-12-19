# Inspect a provider profile safely

Find the interface between OpenCode and its upstream model provider. This lesson inspects the tracked example and runs local tests. It needs no account credentials and makes no inference calls.

## Find the two model names

From the checkout, inspect the default OpenCode model and the corresponding LiteLLM route. This script prints names only:

```sh
cd "$HOME/Development/opencode-stack"
python3.12 - <<'PY_PROFILE'
import json
from pathlib import Path

directory = Path("gateway")
client = json.loads((directory / "opencode/opencode.json").read_text())
gateway = json.loads((directory / "litellm.json").read_text())
alias = client["model"].split("/", 1)[1]
entry = next(model for model in gateway["model_list"] if model["model_name"] == alias)
print("OpenCode model:", client["model"])
print("LiteLLM group:", entry["model_name"])
print("Routing strategy:", entry["litellm_params"]["model"])
PY_PROFILE
```

Expect `local-gateway/auto`, `auto`, and `auto_router/complexity_router`. OpenCode names the local group. The gateway profile connects that group to the classifier and completion deployments.

## Sketch the deployment you would verify

For a candidate upstream, write down its supported API dialect, exact model ID, input modalities, tool support, context and output limits, input and output rates, and rate limits. Leave any unverified number unknown. The checked-in EnMaaS profile illustrates these fields for this Mac. Another provider can use the same OpenCode alias with different verified deployments and admission rules.

## See why the checks matter

```sh
./test.sh
```

The fixtures cover routing, paid admission, image eligibility, and fallback behavior with local test inputs. They show how the gateway handles a choice once you know the deployment’s capabilities and cost. They do not establish that a new upstream accepts requests. Use the [new-device guide](../how-to/set-up-a-new-mac.md) when you are ready to connect one.

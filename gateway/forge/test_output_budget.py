import unittest
import test_scoped_auto as base
from scoped_auto import LEAD_ALIASES
from auto_decision import TIER_MODELS


class Budget(unittest.IsolatedAsyncioTestCase):
    async def test_routes(self):
        for alias, tier in [("auto", t) for t in TIER_MODELS] + [
            (a, None) for a in LEAD_ALIASES
        ]:
            for field in ("max_tokens", "max_completion_tokens"):
                for n in (8192, 8193, 32000, 32001, True, 0, None, "32000"):
                    with self.subTest(alias=alias, tier=tier, field=field, n=n):
                        f = base.ScopedAutoTests()
                        f.setUp()
                        m = f.make_middleware(f.make_router([tier]))
                        data = f.chat(model=alias)
                        del data["max_tokens"]
                        data[field] = n
                        auth = f.worker_auth() if tier else f.lead_auth()
                        result = await f.request(m, data, auth=auth)
                        if n in (8192, 8193, 32000):
                            self.assertEqual(f.status(result), 200)
                            payload = f.relay_payload()[3]
                            self.assertEqual(payload["max_tokens"], n)
                            self.assertEqual(
                                payload["model"], TIER_MODELS[tier] if tier else alias
                            )
                        else:
                            self.assertEqual(f.status(result), 403)
                            self.assertFalse(f.relayed)

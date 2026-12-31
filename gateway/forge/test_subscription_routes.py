import json
import unittest
from unittest.mock import AsyncMock,patch
from gateway import policy
from subscription_routes import SubscriptionRoutes,configure,distinct,GPT


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    def test_internal_catalog(self):
        c=policy("probe")
        self.assertEqual(len(c["model_list"]),1)
        configure(c)
        self.assertEqual([item["litellm_params"]["model"] for item in c["model_list"][1:]],
                         ["chatgpt/"+m for m in (*GPT,"gpt-6.1-terra")])
        self.assertEqual(c["router_settings"]["fallbacks"],[])
        with self.assertRaises(ValueError):
            configure(c)

    def test_credentials(self):
        for bad in [b'bad',b'x'*32]:
            with self.assertRaises(ValueError):
                distinct(b'x'*32,b'y'*32,bad)

    async def test_scoped_relay(self):
        route=SubscriptionRoutes.__new__(SubscriptionRoutes)
        route.master=b'z'*32
        route.app=object()
        with patch("subscription_routes.relay_stream", new_callable=AsyncMock) as relay:
            for alias,model in [('auto',GPT[0]),(GPT[1],GPT[1]),(GPT[2],GPT[2])]:
                raw=json.dumps(dict(model=model,extra_headers={'x-untrusted':'bad'})).encode()
                await route.relay({'headers':[(b'x-private',b'bad')]},None,None,raw,alias)
                args=relay.await_args.args
                self.assertEqual(args[5],alias)
                self.assertNotIn('extra_headers',json.loads(args[4]))
                self.assertNotIn(b'x-private',dict(args[1]['headers']))
            for alias,model in [('auto','foreign'),(GPT[1],GPT[2]),(GPT[0],GPT[0])]:
                with self.assertRaises(ValueError):
                    await route.relay({},None,None,json.dumps(dict(model=model)).encode(),alias)
            self.assertEqual(relay.await_count,3)

class Resolution(unittest.TestCase):
    def test_hosts(self):
        from resolve_subscriptions import resolve
        targets, hosts = resolve(lambda *a, **kw: [(0,0,0,0,("1.1.1.1",443))])
        self.assertEqual(targets, {"1.1.1.1/32", "127.0.0.1/32"})
        self.assertEqual(hosts.splitlines()[2:], ["1.1.1.1 "+h for h in
                         ("opencode.ai","chatgpt.com","auth.openai.com")])

    def test_bad_dns(self):
        from resolve_subscriptions import resolve
        for ip in ["127.0.0.1","192.168.1.5","::1","169.254.169.254","ff02::1"]:
            with self.assertRaises(ValueError):
                resolve(lambda *a, **kw: [(0,0,0,0,(ip,443))])

class Seed(unittest.TestCase):
    def test_seed(self):
        from seed_login import seed
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as root:
            source, target = Path(root)/"seed", Path(root)/"target"
            source.write_text("{}")
            with self.assertRaises(ValueError):
                seed(source,target)
            self.assertFalse(target.exists())
            source.write_text(json.dumps(dict(access_token="synthetic",refresh_token="synthetic")))
            seed(source,target)
            self.assertEqual(target.stat().st_mode & 0o777,0o600)
            with self.assertRaises(FileExistsError):
                seed(source,target)

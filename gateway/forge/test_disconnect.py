import asyncio, unittest
from opencode_stream import relay_stream

class FinishedStream(unittest.IsolatedAsyncioTestCase):
    async def test_http_disconnect_after_final_body_is_success(self):
        end = asyncio.Event()
        async def receive():
            await end.wait()
            return {"type":"http.disconnect"}
        async def send(event):
            if event["type"]=="http.response.body" and not event.get("more_body"):
                end.set()
        async def upstream(scope,receive,send):
            await send({"type":"http.response.start","status":200,"headers":[]})
            await send({"type":"http.response.body","body":b'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',"more_body":False})
            await asyncio.sleep(.01)
        result=await relay_stream(upstream,{},receive,send,b"{}","auto")
        self.assertTrue(result["completed"],result)
        self.assertFalse(result["cancelled"])

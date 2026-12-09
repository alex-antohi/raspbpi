# Writing a module

Create a `.py` file (or a package) in `/etc/raspbpi/modules/`, then run
`sudo systemctl restart raspbpi`. It shows up in the dashboard and CLI
automatically.

```python
import asyncio
from raspbpi.core import Module, Route

class Hello(Module):
    name = "hello"                       # used in config, CLI and API
    description = "Says hello"
    default_config = {"interval": 60}    # merged with modules.hello in config.yaml

    async def on_start(self):            # set up; don't block. Raise to signal failure.
        self.count = 0
        self.create_task(self._loop())   # cancelled automatically on stop

    async def on_stop(self):             # release sockets, connections, ...
        pass

    async def _loop(self):
        while True:
            self.count += 1
            self.log.info("hello #%d", self.count)
            await asyncio.sleep(self.config["interval"])

    def status(self):                    # shown on the dashboard card
        return {"greetings": self.count}

    def api_routes(self):                # -> /api/m/hello/count
        return [Route("GET", "count", self._count, "How many greetings")]

    async def _count(self, request):
        return {"count": self.count}
```

```yaml
# config.yaml
modules:
  hello:
    enabled: true
    interval: 10
```

Rules of thumb:

* Everything runs on one asyncio event loop. Use `await asyncio.to_thread(fn)` for
  blocking or CPU-heavy work, so DNS and audio stay smooth.
* If a background task created with `self.create_task(...)` dies, the module is
  marked failed and restarted with backoff (5 s, 10 s, 20 s ... up to 5 min).
  Raise `FatalModuleError` for problems a retry can't fix, like a missing API key.
* `self.data_dir` is a private, persistent directory for the module.
* `self.notify("title", "message", priority=4)` sends an alert to the dashboard and your phone.
* `self.manager.get("adblock")` gives you another module. For example, a Discord
  command could pause the ad blocker.
* Missing dependencies don't take the server down: the module just shows as
  `unavailable` with the import error. Install extra packages with
  `sudo /opt/raspbpi/venv/bin/pip install <package>`.

See `examples/wakeonlan.py` for a complete example with config validation and API endpoints.

Back to the [README](../README.md).

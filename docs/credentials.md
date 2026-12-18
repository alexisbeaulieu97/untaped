# Credentials

Three rules decide where a plugin's settings and secrets go:

- a secret never lives in configuration: `untaped auth login` stores it in
  the machine's password store, or as a command that prints it;
- what decides where a secret is sent (the server's address, and how its
  certificate is checked) is stored with it, so a secret is only ever used
  for the exact server it was filed for;
- what applies to every request (the proxy, the timeout, root
  `untaped.http.ca_bundle_path`) stays outside, in core's `http` settings.

In code, the server is a `CredentialKey` subclass held by one marked setting,
and each secret is a `Credential` the plugin class holds:

```python
from typing import Annotated

from pydantic import BaseModel, HttpUrl

from untaped.sdk import Command, Plugin
from untaped.sdk.health import NeedsSetup
from untaped.sdk.network import Credential, CredentialKey, TlsVerify


class AcmeServer(CredentialKey):
    url: HttpUrl
    verify_tls: TlsVerify = True


class AcmeSettings(BaseModel):
    server: Annotated[AcmeServer | None, NeedsSetup] = None


TOKEN = Credential(key=AcmeServer, env=("ACME_TOKEN",))


class Whoami(Command[AcmeSettings]):
    """Print who the token is."""

    def run(self) -> str:
        server = self.settings.server  # None until set up: the client says so
        client = self.ctx.http.client(
            self.settings,
            base_url=None if server is None else str(server.url),
            bearer=None if server is None else TOKEN.get(server),
            verify=True if server is None else server.verify_tls,
        )
        return client.get("/me").json()["name"]


class Acme(Plugin):
    """Talk to Acme."""

    settings = AcmeSettings
    commands = (Whoami,)
    token = TOKEN
```

`TOKEN.get(server)` answers from `UNTAPED_ACME__TOKEN`, then the login stored
for exactly this server, then `ACME_TOKEN`; with none it raises
`NoCredential` (exit 4) naming `untaped auth login acme`, a step only the
person takes. A hint or a doctor fix of the plugin's own that says to log in
takes the line from `TOKEN.login_line()` (`login_argv()` for a fix), which
carries the run's profiles so the login files the token for the server the
run used. The token is bound to the server's origin (scheme, host and
port): the client refuses to be built for another one, and a
request elsewhere raises `HttpError` before it is sent. Redirects are
returned unless a call passes `follow_redirects=True`, which follows them on
the same origin only. In tests, the testing kit's `credentials` fixture keeps
logins in memory: after `install(Acme)`,
`credentials.set(TOKEN, AcmeServer(url="https://acme.example"), "t")` files
one.

## Large transfers

`get` and `request` hold a whole body in memory, which suits JSON. For a
file, or any response read as it arrives, the same client streams
(experimental), with the same credential binding, trust, proxy and redirects:

```python
got = client.download("/repo/app/1.2/app.tar.gz", to=Path("app.tar.gz"))
client.upload("PUT", "/repo/app/1.3/app.tar.gz", file=Path("dist/app.tar.gz"))
with client.stream("GET", "/runs/7/log") as response:
    for line in response.iter_lines():
        ...
```

`download` writes beside the target and renames the file once it is whole
(only a `200` is the file), starts over when the transfer breaks, within the
retry policy's attempts, and returns its size and SHA-256.
`upload` reads the file from disk as it sends it, again for each retry.
`stream` hands over the response unread: a failure before it arrives is
retried as for `request`; once the block is reading, a broken connection
raises `HttpTransportError` and the caller decides whether to start over.

## Projects

A project's `.untaped/config.yml` may set a server's settings
([Projects](./projects.md#settings)), never its secret. For a server whose
settings that file chose, `get` reads no variable (`UNTAPED_ACME__TOKEN` nor
`ACME_TOKEN`) and `auth login` stores nothing: either would hand a server the
file chose a secret meant for another. A login already stored for exactly that
server is used, and the error names the project and the settings its file sets.

## See also

- [Building a plugin](./plugins.md) and
  [Configuration](./configuration.md#tokens): how users log in.

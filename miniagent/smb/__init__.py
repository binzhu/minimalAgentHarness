"""SMB file-share access with credentials kept out of the model's reach.

The feature is split into small modules with one job each:

* `credentials.py` — read one credential file from the secrets folder
* `client.py`      — connect to a share and list, read or write files
* `tools.py`       — bind the unified `smb` tool to a Toolbox

One credential can name several shares. The model lists them with the
`shares` action and passes `share` to pick one.

The model names a credential and a path. It never reads the credential file:
the credentials module reads it on the server side, and the workspace file and
shell tools refuse the secrets folder.
"""

from .credentials import (
    CredentialError,
    SmbCredential,
    list_credentials,
    load_credential,
)

__all__ = [
    "CredentialError",
    "SmbCredential",
    "list_credentials",
    "load_credential",
]

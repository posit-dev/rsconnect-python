# Programmatic Provisioning

Posit Connect supports the programmatic bootstrapping of an administrator API key
for scripted provisioning tasks. This process is supported by the `rsconnect bootstrap` command,
which uses a JSON Web Token to request an initial API key from a fresh Connect instance running version 2024.05.0 or later.

```bash
rsconnect bootstrap \
    --server https://connect.example.org:3939 \
    --jwt-keypath /path/to/secret.key
```

The bootstrap API key is for an installation controller. On Connect versions where the bootstrap API key does not belong to a user, the key cannot own or deploy content. To deploy content, create a user and an API key for that user.

A full description on how to use `rsconnect bootstrap` in a provisioning workflow is provided in the Connect administrator guide's
[programmatic provisioning](https://docs.posit.co/connect/admin/programmatic-provisioning) documentation.

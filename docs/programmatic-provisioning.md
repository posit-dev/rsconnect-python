# Programmatic Provisioning

The `rsconnect bootstrap` command uses a JSON Web Token to request an API key for
programmatic provisioning from a Connect instance running version 2024.05.0 or later.

```bash
rsconnect bootstrap \
    --server https://connect.example.org:3939 \
    --jwt-keypath /path/to/secret.key
```

A bootstrap key that belongs to a service principal cannot own or deploy content.
For deployment instructions, see [Deploying Content](deploying.md).

A full description on how to use `rsconnect bootstrap` in a provisioning workflow is provided in the Connect administrator guide's
[programmatic provisioning](https://docs.posit.co/connect/admin/programmatic-provisioning) documentation.

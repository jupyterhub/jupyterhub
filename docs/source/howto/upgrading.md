(howto:upgrading-jupyterhub)=

# Upgrading JupyterHub

JupyterHub offers easy upgrade pathways between minor versions. This
document describes how to do these upgrades.

If you are using {ref}`a JupyterHub distribution <index/distributions>`, you
should consult the distribution's documentation on how to upgrade. This documentation is
for those who have set up their JupyterHub without using a distribution.

This documentation is lengthy because it is quite detailed. Most likely, upgrading
JupyterHub is painless, quick and with minimal user interruption.

The steps are discussed in detail, so if you get stuck at any step you can always refer to this guide.

For specific version migrations:

```{toctree}
:maxdepth: 1

./upgrading-v6
./upgrading-v5
```

## Read the Changelog

The [changelog](changelog) contains information on what has
changed with the new JupyterHub release and any deprecation warnings.
Read these notes to familiarize yourself with the coming changes. There
might be new releases of the authenticators and spawners you use, so
read the changelogs for those too!

## Notify your users

If you use the default configuration where `configurable-http-proxy`
is managed by JupyterHub, your users will see service disruption during
the upgrade process. You should notify them, and pick a time to do the
upgrade where they will be least disrupted.

If you use a different proxy or run `configurable-http-proxy`
independent of JupyterHub, your users will be able to continue using notebook
servers they had already launched, but will not be able to launch new servers or sign in.

## Backup database and config

Before doing an upgrade, it is critical to back up:

1. Your JupyterHub database (SQLite by default, or MySQL / Postgres if you used those).
   If you use SQLite (the default), you should backup the `jupyterhub.sqlite` file.
2. Your `jupyterhub_config.py` file.
3. Your users' home directories. This is unlikely to be affected directly by
   a JupyterHub upgrade, but we recommend a backup since user data is critical.

## Shut down JupyterHub

Shut down the JupyterHub process. This would vary depending on how you
have set up JupyterHub to run. It is most likely using a process
supervisor of some sort (`systemd` or `supervisord` or even `docker`).
Use the supervisor-specific command to stop the JupyterHub process.

## Upgrade JupyterHub packages

There are two environments where the `jupyterhub` package is installed:

1. The _hub environment_: where the JupyterHub server process
   runs. This is started with the `jupyterhub` command, and is what
   people generally think of as JupyterHub.
2. The _notebook user environments_: where the user notebook
   servers are launched from, and is probably custom to your own
   installation. This could be just one environment (different from the
   hub environment) that is shared by all users, one environment
   per user, or the same environment as the hub environment. The hub
   launched the `jupyterhub-singleuser` command in this environment,
   which in turn starts the notebook server.

You need to make sure the version of the `jupyterhub` package matches
in both these environments. If you installed `jupyterhub` with pip,
you can upgrade it with:

```bash
python3 -m pip install --upgrade jupyterhub==<version>
```

Where `<version>` is the version of JupyterHub you are upgrading to.

If you used `conda` to install `jupyterhub`, you should upgrade it
with:

```bash
conda install -c conda-forge jupyterhub==<version>
```

You should also check for new releases of the authenticator and spawner you
are using. You might wish to upgrade those packages, too, along with JupyterHub
or upgrade them separately.

## Upgrade JupyterHub database

Once new packages are installed, you need to upgrade the JupyterHub
database. From the hub environment, in the same directory as your
`jupyterhub_config.py` file, you should run:

```bash
jupyterhub upgrade-db
```

This should find the location of your database, and run the necessary upgrades
for it.

The `jupyterhub upgrade-db` subcommand runs the schema upgrade and exits without starting the Hub. If you would rather have the upgrade run as part of starting the Hub, pass the `--upgrade-db` flag to `jupyterhub` instead, and the Hub will upgrade the schema during startup if one is needed.

```{note}
Starting in JupyterHub 6.2, the explicit `upgrade-db` step is optional,
as the database will be upgraded by default on startup.
To opt out of this, set `JupyterHub.upgrade_db = False` to preserve pre-6.2 behavior
```

### What happens if I delete my database?

Information that resides only in the Hub database includes:

- active login tokens (user cookies, service tokens)
- users added via JupyterHub UI or API, instead of config files
- info about running servers
- resources associated with user servers (for example storage volumes or containers)

If you do not have a database backup and need to start from a fresh database:

- Users/groups specified in the configuration file will be automatically created
- Users/groups managed by an external authentication provider should be automatically created when they first login
- Some resources associated with user servers may be orphaned.
  For example, some spawners create and mount external storage volumes and record the volume name in the database.
  If a new volume is automatically created in the new database you may need to manually synchronise or clean up the old resources.

## Start JupyterHub

Once the database upgrade is completed, start the `jupyterhub`
process again.

1. Log in and start the server to make sure things work as
   expected.
2. Check the logs for any errors or deprecation warnings. You
   might have to update your `jupyterhub_config.py` file to
   deal with any deprecated options.

Congratulations, your JupyterHub has been upgraded!

## Rolling back upgrades

If something goes wrong and you need to downgrade JupyterHub, you likely need to roll back database changes.
Often, the easiest way to do this is to restore the database from the backup you made (you did make a backup, right?) prior to upgrade.

JupyterHub 6.2 adds a `jupyterhub downgrade-db` command, which lets you roll back the database upgrade in-place.
This is rarely used, and supported on a best-effort basis, but most schema upgrades are simple column/table additions which can be safely reversed.

Schema downgrades must be done **before downgrading the JupyterHub package**, because e.g. JupyterHub 6 knows how to downgrade to JupyterHub 5, but JupyterHub 5 does not.

If you are downgrading from an older version of JupyterHub, you can access the `alembic downgrade` command via the `python3 -m jupyterhub.dbutil alembic` utility.
A table of recent revisions:

| JupyterHub Version | alembic revision |
| ------------------ | ---------------- |
| 6.0-6.2            | `f460b0348206`   |
| 5.x                | `4621fec11365`   |
| 4.x                | `0eee8c825d24`   |

So to downgrade from JupyterHub 6.0 to JupyterHub 5:

```
python3 -m jupyterhub.dbutil alembic downgrade 4621fec11365
```

or from JupyterHub 6.2 to 6.1:

```
jupyterhub downgrade-db 6.1
```

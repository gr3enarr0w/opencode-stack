# Installation inventory

Run `python3 gateway/install_inventory.py --home "$HOME"` to produce a JSON inventory of known local paths and a conservative cleanup preview. Use an absolute temporary home to inspect a fixture. The command reads only; it does not remove files, modify services, or print configuration contents. Paths and candidate artifacts need manual review: their presence does not prove ownership or staleness. The inventory does not discover every installation or establish whether a service is running.

The migration backup compares the current OpenCode configuration with the before and after bytes recorded by profile migration. An exact after match is managed, a before match indicates an interrupted apply, and other contents indicate drift. Invalid or inaccessible evidence is unverified. After rollback there is no backup, so an existing configuration is untracked. Symlinks are reported and not traversed. Review the backup and local changes before any recovery or deletion.

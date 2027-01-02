# Design

`postgresql.service` is the unit that pulls in the cluster unit, so the mask stops the
server without deleting the cluster or a binary. `initdb` and `postgres` stay usable.

The registration id is still read before the job account owns the file.

Not part of this change: the cloud-init local stage (median 7.5 s) and the SSM read
(median 4.3 s). Their cause is not measured yet.

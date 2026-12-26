# Design

- `[worker].labels` owns the full `name:host` item. The documented form already has the
  executor, and the controller already removes it for its queue filter. A second place
  that adds `:host` could disagree with the first.
- The check compares bytes and does not sort. The order has no meaning for Forgejo or the
  controller, so an operator can reorder the list at no cost. A sorted fill would change
  the user data of every running deployment.
- The placeholder has no quotes, because quotes would change the published bytes. This is
  safe: the configuration accepts only letters, digits and `._:/-` in a label.

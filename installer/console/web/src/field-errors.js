// A server validation result describes the submitted draft. Once a field is
// edited, its old message must not describe the new value. Save/navigation still
// validates the complete draft again on the server.
export function clearFieldErrors(errors, ...paths) {
  const contains = (parent, child) => child === parent || child.startsWith(parent + ".") || child.startsWith(parent + "[");
  return errors.filter(({ field }) => !paths.some((path) => contains(path, field) || contains(field, path)));
}

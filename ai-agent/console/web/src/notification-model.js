// A request keeps the module/page where it started, including late rejections.
// Keyed notices represent ongoing module state; shell notices have no module.
export function notificationId(module, key) {
  const prefix = `${module || "shell"}::`;
  const value = String(key);
  return value.startsWith(prefix) ? value : prefix + value;
}

export function addNotification(items, notice) {
  if (!notice.keyed && (notice.type === "success" || notice.type === "info") && items.some((item) => !item.keyed && item.module === notice.module && item.route === notice.route && item.type === notice.type && item.content === notice.content)) return items;
  const others = items.filter((item) => item.id !== notice.id);
  if (notice.keyed) return [...others, notice];
  // A late error in another module must not evict a current error or a
  // keyed installation/reconnection notice from the global collection.
  const recent = others.filter((item) => item.module === notice.module && !item.keyed).slice(-4);
  const retained = new Set(recent.map((item) => item.id));
  return [...others.filter((item) =>
    item.module !== notice.module || item.keyed || retained.has(item.id)), notice];
}

export function discardTransientNotices(items, module, route) {
  return items.filter((item) => (item.type !== "success" && item.type !== "info") ||
    (item.module === module && item.route === route));
}

export function visibleNotifications(items, module, route) {
  return items.filter((item) => !item.module ||
    item.module === module && (!item.route || item.route === route))
    .map(({ module: _module, route: _route, keyed: _keyed, ...item }) => item);
}

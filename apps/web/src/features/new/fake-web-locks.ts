type Grant = (lock: { name: string } | null) => unknown;

export function fakeWebLocks() {
  const held = new Set<string>();
  const elsewhere = new Set<string>();
  const locks = {
    async request(name: string, ...args: [Grant] | [{ ifAvailable?: boolean }, Grant]) {
      const [opts, grant] = args.length === 1 ? [{}, args[0]] : args;
      const taken = () => held.has(name) || elsewhere.has(name);
      if (opts.ifAvailable && taken()) return grant(null);
      while (taken()) await new Promise((r) => setTimeout(r, 1));
      held.add(name);
      try { return await grant({ name }); } finally { held.delete(name); }
    },
  };
  return { locks, held, elsewhere };
}

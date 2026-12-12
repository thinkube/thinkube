# Platform parts policy — each part does its own job (Thinkube platform default)

Each part of the platform has one purpose: the LLM gateway serves models,
Mill runs data transformations, Forge trains, the Scheduler gives work its
turn on the nodes. An extension's CLAUDE.md and README state its purpose.

- Before adding a feature to a part, name the line of its purpose that the
  feature serves. If none does, stop and say which part it belongs to.
- A capability that part lacks is added to that part. Never add it to
  another part because that part is closer at hand.
- A part that refuses something its purpose covers has a defect: fix the
  refusal, do not work around it in another part.

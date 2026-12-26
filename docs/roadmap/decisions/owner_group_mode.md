# Decision: the owner's turns in an all-trusted group get the owner's mode (G8.5)

## Decision

In a group whose current members are only the owner (`access.owner`) and
contacts trusted on their own (paired, or allowed under `dm_policy: open`),
the owner's turns run the session in `agent.owner_permission_mode` for that
turn and switch back to `agent.permission_mode` afterwards. Groups with a
guest or stranger member, and every other conversation, keep the prompting
mode. Membership is looked up from Signal per turn and the check fails closed
(unknown membership, lookup error, untrusted member -> prompting mode).

## Trade-off considered

Prompt injection: in a group, other members' messages are in the session's
context, so an owner-mode turn (which may run tools without asking) could be
steered by a group member's text. The mitigation is the membership rule: only
people trusted on their own are present, so the residual risk is a trusted
contact deliberately steering the owner's turn — the same trust the owner
already extends to those contacts in their DMs. Guests and strangers never
qualify, because their trust is group-scoped and conditional on the owner
being present and approving, not a standing delegation. The per-turn switch
(and restore even on failure) keeps the exposure to the owner's own turns
instead of the whole group session.

## Alternatives rejected

- Owner mode for the whole group session: would let any member's message run
  tools unasked during anyone's turn — broader exposure, rejected.
- No owner mode in groups at all: the owner is the one person whose tool use
  should not be second-guessed; rejected as the feature's purpose.

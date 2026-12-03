"""WhatsApp AI orchestrator (``WA_PIPELINE_V2``).

Shared contract modules (owned by the Foundation workstream; owners may
extend but not break signatures):

- ``errors``  — ``ErrorCode`` taxonomy and ``CapabilityError``
- ``context`` — ``TurnContext`` and its frozen parts (deep-immutable)
- ``plan``    — ``Plan`` / ``PlannedPart`` / ``TurnRecord`` / ``ConversationUpdate``
- ``facts``   — typed ``Fact`` values and the immutable ``FactTable``
- ``capabilities.registry`` — ``CapabilitySpec`` registry
- ``timing``  — every timing constant (design §14.4)

Design: docs/whatsapp-ai-orchestrator-design.md (revision 2).
Contracts: docs/wa-orchestrator-contracts.md.

Code review rule: no ``object.__setattr__`` anywhere in this package.
"""

# Orion HUD Upstream Baseline

Orion uses eadmin2/jarvis_ai as the upstream HUD, voice, and orchestration application baseline.

- Upstream repository: https://github.com/eadmin2/jarvis_ai.git
- Pinned upstream commit: 88998de8369e9d36f6d434b5e01feb93fcf1c33f
- Upstream license: MIT
- Upstream copyright retained in LICENSE
- Orion fork: https://github.com/S-Pillow/jarvis_ai.git
- Orion adaptation branch: orion-mvp

## Orion intent boundaries

The upstream application is adopted for its Hermes-native HUD, voice pipeline, typed chat,
live agent activity, STOP and barge-in behavior, approval-event UX, media panels, and local
browser control surface.

Orion does not adopt any memory architecture that conflicts with the accepted Orion memory system.
iai remains the authoritative memory and semantic-recall engine. Obsidian remains the authoritative
human-facing vault. Orion's accepted inbox, destination recommendation, approval broker, and recovery
controls remain the document-management path.

P4-01 Revised changes only user-facing HUD branding and an Orion config overlay.
It does not modify server/server.py, the Hermes protocol implementation, iai, the accepted Orion vault
services, or runtime secrets.

Internal upstream compatibility names may remain where renaming them would create unnecessary divergence.
User-facing product identity is Orion.

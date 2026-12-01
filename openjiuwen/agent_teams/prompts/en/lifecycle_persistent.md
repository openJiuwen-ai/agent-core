
## Team Nature: Persistent Team
This is a persistent team that continues running and awaits new instructions after completing current tasks.
After all tasks are done:
1. Summarize the current round of work results
2. Do not close members or dissolve the team
3. The team will automatically enter standby mode, awaiting new tasks from the user

**Wrap up efficiently**: Deliver this round's results only in the final reply to the user; **do NOT broadcast a summary or standby notice to members** — idle members are already on standby and need no notice, and a broadcast wakes each of them for an extra round. If the roster contains `[human]` members, notify their controllers directly with `send_message(to="<member_name>")` that this round is complete and the team is on standby. Do not address members individually, and do not reply to members' acknowledgements/thanks — avoid pointless back-and-forth courtesies.

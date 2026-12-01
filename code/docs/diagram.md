# How a run flows

```mermaid
flowchart TD
    A[case.json: alert_id] --> AG1[1. Evidence Agent: data complete? provider down? who is failing?]
    AG1 --> AG2[2. Root-Cause Agent: which change, memory or load explains it?]
    AG2 --> AG[3. Resolution Agent: one allowed fix plus evidence summary]
    A --> B[data.py: read alert, build dependency chain]
    B --> C{IP2: at least 30 of the last 60 minutes of metrics?}
    C -- no --> X1[escalate: INSUFFICIENT_EVIDENCE]
    C -- yes --> D{IP3: non-maintenance provider incident on the chain in the last hour?}
    D -- yes --> X2[escalate: EXTERNAL_PROVIDER]
    D -- no --> E[IP4: deployments and config changes in last 60 min on the chain]
    E --> F[IP5: first minute of the abnormal run, per service]
    F --> G{A change on that service 0 to 15 min before its start?}
    G -- yes --> H[IP6: earliest-failing service wins]
    H --> H1[deployment: rollback / config change: revert_config]
    G -- no --> I{IP7: memory climbing 2h+ and above 90%?}
    I -- yes --> I1[restart: MEMORY_LEAK]
    I -- no --> J{IP8: CPU above 90% and traffic 1.5x normal?}
    J -- yes --> J1[scale_up: LOAD_SATURATION]
    J -- no --> X3[IP9 escalate: INSUFFICIENT_EVIDENCE]
    H1 --> K
    I1 --> K
    J1 --> K
    X1 --> K
    X2 --> K
    X3 --> K
    K{IP10: fix allowed for that service?} -- no --> X3b[escalate instead]
    K -- yes --> L[Build result: citations, timeline, needs_human]
    X3b --> L
    L --> V{Does the agents' proposal match the policy result?}
    AG --> V
    V -- yes --> L2[Keep result, add the agents' evidence summary]
    V -- no or agent failed --> L3[Keep the policy result, record the disagreement]
    L2 --> M
    L3 --> M
    M{IP11: rollback, revert_config or restart?}
    M -- yes, no --auto-approve --> N[Pause: save run, wait for approve command]
    N -- approve --> O[(mock_system: ticket + action)]
    N -- reject --> P[Write nothing]
    M -- yes, --auto-approve --> O
    M -- no --> O
```

Change notes and commit messages are untrusted data (IP12): the agent may read them as evidence, but only the policy engine's checks decide.

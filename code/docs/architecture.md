# UC3 architecture

```mermaid
flowchart TD
    A[Alert ID] --> B[Load alert and one-hour metrics]
    B --> C{Metrics coverage sufficient?}
    C -- No --> Z[Escalate: insufficient evidence]
    C -- Yes --> D[Expand transitive dependencies]
    D --> E{Overlapping provider incident?}
    E -- Yes --> P[Escalate: external provider]
    E -- No --> F[Inspect 60-minute deployments and config changes]
    F --> G{Change explains metric onset within 15 min?}
    G -- Yes --> H[Select rollback or config revert]
    G -- No --> I{Sustained memory leak?}
    I -- Yes --> J[Restart]
    I -- No --> K{CPU and traffic saturation?}
    K -- Yes --> L[Scale up]
    K -- No --> Z
    H --> M[Allowed-fix safety gate]
    J --> M
    L --> M
    M --> N{Human approval required?}
    N -- Yes --> O[Pause for on-call approval]
    N -- No --> Q[Write ITSM ticket and action]
    O --> Q
    P --> Q
    Z --> Q
```

```mermaid
graph TD
    A1[astr_agent_sdk.message]
    A2[astr_agent_sdk.tool]
    
    A3[astrbot_sdk.api.event.message_type]
    A4[astrbot_sdk.api.basic.entities]

    B1[astrbot_sdk.api.message.components] --> A1
    B2[astrbot_sdk.api.message.chain] --> B1
    B3[astrbot_sdk.api.provider.entities] --> A4

    C1[astrbot_sdk.api.star.context] --> B2
    C1 --> B3
    C1 --> A2

    D1[astrbot_sdk.runtime.rpc]
    D2[astrbot_sdk.runtime.stars.virtual] --> C1

    E1[astrbot_sdk.runtime.stars.new_star] --> D1
    E1 --> D2
    E2[astrbot_sdk.runtime.stars.legacy_star] --> D2

    F1[astrbot_sdk.runtime.galaxy] --> E1
    F1 --> E2

    G1[astrbot_sdk.cli.main] --> F1
```
todo:

- [x] 阅读 /src/astr_agent_sdk/message.py
- [x] 阅读 /src/astrbot_sdk/api/event/message_type.py
- [x] 阅读 /src/astrbot_sdk/api/message/components.py
- [x] 阅读 /src/astrbot_sdk/api/message/chain.py
- [x] 阅读 /src/astrbot_sdk/api/star/context.py

**下一阶段：动态流转与运行时**
- [ ] 阅读 /src/astrbot_sdk/api/event/astr_message_event.py (事件包装)
- [ ] 阅读 /src/astrbot_sdk/runtime/stars/registry.py (处理函数注册)
- [ ] 阅读 /src/astrbot_sdk/runtime/rpc/request_helper.py (RPC 请求处理)
- [ ] 阅读 /src/astrbot_sdk/runtime/stars/new_star_utils.py (RPC 代理工具)
- [ ] 阅读 /src/astrbot_sdk/runtime/galaxy.py (系统总调度)
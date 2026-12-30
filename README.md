# Codex-Task-Continuation-Workbench
Codex任务续跑工作台是一个本地辅助工具：当 Codex 的 5 小时额度或周额度**确实曾耗尽、随后被服务端确认恢复且整体重新可用**时，它会向你自己指定的已有本地 Codex 对话发送一次原样「继续」。工具同时提供中文工作台，用来查看额度、管理对话名单、暂停或恢复自动发送。

Codex Task Continuation Workbench is a local desktop companion. When a Codex 5-hour or weekly quota window was **actually observed as exhausted and later confirmed by the service as reset and usable again**, it sends one literal "继续" (Continue) to an existing local Codex conversation that you explicitly select. It also provides a Chinese-language workbench for viewing quota status, managing the conversation list, and pausing or resuming delivery.

> 本工具不是 OpenAI 官方产品，与 OpenAI 没有隶属、合作或背书关系。Codex 及相关名称、服务归其各自权利人所有。  
> This is not an official OpenAI product. It is not affiliated with, sponsored by, or endorsed by OpenAI. Codex and related names and services belong to their respective owners.

## 重要边界（先读） / Capability Limits (Read First)

**本工具只适合给已有任务发「继续」。** 更准确地说，它只向名单中已经存在的本地 Codex 对话发送一次原样「继续」。它不是无人值守的任务执行器，以下三件事不会替你做：

- **不会新建任务或对话。** 要开始新任务，请你在 Codex 中自行创建并发起初始请求。
- **不会在 Codex 提问时替你选择选项**，也不会代你回答需要你确认的问题。
- **不会替你点击 Plan 的「是，执行计划」。** Codex 给出执行计划时，请你在 Codex 中审阅后自行确认。

遇到提问、工具审批或 Plan 确认时，任务仍需你本人在 Codex 中处理。本工具不会代选、代答或确认计划。

**This tool only continues existing tasks.** More precisely, it sends one literal "Continue" to a local Codex conversation that already exists and is on your list. It is not an unattended task executor and will not make these decisions for you:

- **It will not create a new task or conversation.** To start something new, create it and send the initial request yourself in Codex.
- **It will not choose an option for you when Codex asks a question**, and will not answer confirmation questions on your behalf.
- **It will not click "Yes, execute the plan" for you.** When Codex presents a plan, review it and confirm it yourself in Codex.

When there is a question, a tool approval, or a Plan confirmation, the task still needs you to handle it in Codex. This tool will not select an option, provide an answer, or confirm a plan on your behalf.

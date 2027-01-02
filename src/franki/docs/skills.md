# Install and use skills

A skill gives franki reusable instructions for a task. The Skills tab manages skills for everyone who uses this host.

## Default skill permissions

**Every new skill starts Unreviewed and inactive.** This applies to imports, installations approved in Chat or by voice, and folders franki discovers for the first time. Installing a skill saves the files. It runs no scripts and grants no permissions.

To try a skill, say “Franki, use your Ponytail skill to review how we built that web page.” You can also type a request in Chat. For an Unreviewed skill, franki offers **Restricted** activation with no additional permissions. Approve on the same connection within 60 seconds. franki saves that choice for this version on this host and continues the original request. Cancel to leave it inactive.

You can also open **Skills → Installed → Review** in the signed-in browser, choose **Restricted** and select **Save permissions**. Use this screen for Trusted activation, additional permissions and any disabled or suspended skill. Background tasks can use active skills but cannot activate one.

| Trust level | When franki can use the skill |
| --- | --- |
| Unreviewed | Inactive until you approve Restricted activation or save a trust level in Skills. |
| Restricted | Only when you request it by name. |
| Trusted | By name or automatically when a task matches its name or description. |
| Disabled | Inactive with all additional permissions revoked. |

Choosing **Trusted** enables automatic matching. It grants no additional tools. To stop using an active skill, choose **Manage → Disabled → Save permissions**. A change applies across the host and cannot undo an action already dispatched.

## Find and install skills

1. Open **Skills** and search for a public term such as `csv`. You can also paste a GitHub skill folder or `SKILL.md` link, or a [skills.sh](https://skills.sh/) skill page. **Import SKILL.md** reads one Markdown file from your device.
2. Choose **Review** for a search result. Check the source, read the **Local scan** findings and use **Package files** to inspect supporting text. **Request AI review** is optional.
3. Choose **Install inactive** within ten minutes to save the reviewed copy. **All skills** returns without installing. When you are ready to activate the skill, follow the steps above.

In Chat or by voice, ask “Find skills for CSV” or “Search the internet for skills to summarize PDFs.” In the same conversation, ask “Install skill one” within ten minutes. You can also type “Install skill from” followed by a public GitHub or skills.sh link. Review the proposal and approve once or cancel. Voice reads a summary. Only the signed-in Skills tab can grant lasting access to additional tools. “List skills” shows installed names and trust levels.

Search sends your search terms to skills.sh. A preview downloads the public repository from GitHub. These direct requests work independently of general web search. Keep private information out of queries.

## Review risk and grant access

The local scanner looks for instructions that override rules, requests for sensitive data, network destinations, encoded commands, software installation and attempts to change memory. It flags scripts and binary files for inspection. These are clues, and a clean scan cannot prove safety.

**Request AI review** sends up to 12,000 characters of package names and text, starting with SKILL.md, to your configured reply provider. It needs file sharing, may incur provider charges and can expose secrets in those files. This separate request has no tools, personality or conversation history. The assessment cannot grant permissions. Partial reports omit some content.

## What an active skill can access

Restricted and Trusted skills can read their own listed text files, use local utilities and look up franki documentation. **All additional permissions start unchecked.** Select only the ones the task needs and choose **Save permissions**. Use **Manage** to review them later.

| Permission | What it allows |
| --- | --- |
| Read conversation history and personal memory | Adds normal conversation context and memory lookup tools when [provider privacy](providers.md) allows them. |
| Save personal memory | Allows saving facts separately from reading memory. The built-in forget and settings tools stay unavailable. |
| Run shell commands | Allows requesting commands under your Linux account, including file, credential and network access. Computer tools must be enabled. **Every skill command requires confirmation**, including routine commands. |
| MCP tools | Grants access to individual tools on a configured server. Only tools set to **Allow** or **Confirm** appear. Host and server [approval rules](security.md) still apply. |

For example, to let a skill search your KMS, select only the KMS search tool. Leave the write tools unchecked. If search is set to **Confirm**, franki still asks before calling it. A skill’s `allowed-tools` metadata cannot authorize a call.

## Changed or suspended skills

For imports, franki records the source, installation date, Git commit when available and SHA-256 hashes of the files. **Refresh** checks installed folders. franki also checks the selected copy before use. Hashes identify the files you reviewed. They cannot establish that the contents are safe.

If you see **Changed · suspended**, franki detected a file change or could no longer verify the package. Restarting or restoring the previous files alone leaves the suspension in place.

1. Choose **Review** and check the changed paths. Inspect the source and files again. If the package is unreadable, restore a known good copy first.
2. If you trust this copy, choose a trust level and grant only the permissions it needs. Previous grants are cleared for review. Choose **Save permissions**.
3. If you cannot verify the changes, leave the skill inactive. Check **Debug log → All requests** for skill activations, tool calls and permission decisions.

## Use a skill

After activating the example below, type `/skill release-notes Draft a changelog. We added CSV export and fixed a login error.` Or say “Use the release notes skill to draft a changelog. We added CSV export and fixed a login error.” This example needs no extra permissions. For a longer job, select **Run in background** in Chat. The same permissions apply. Review any pending action in **Tasks**.

Skill use requires **franki configuration → Provider privacy → Share file contents and external tool results**. The reply provider receives the selected skill’s instructions and file list alongside your request. It can read listed text references as needed.

Skill replies stay visible in the local archive and are excluded from ordinary model history, automatic memory extraction, summaries and semantic indexing. With memory sharing enabled, you can refer to the preceding named request with “Use that skill again.” Asking whether an answer matched your question sends the preceding request and outcome to the reply model for a separate comparison with tools off.

## Review files once

For a local review, franki can use paths from completed computer activity in this conversation when memory, file and command sharing allow it. A web page review may include a matching Python generator and HTML file. This lookup does not give a skill access to the surrounding conversation. If the target is unclear, name the skill and give the full paths. Quote paths containing spaces.

Check each path and the reply model in the separate file prompt. Approval shares a single snapshot of up to four regular UTF-8 files, 64 KiB total. Computer tools and file sharing must be enabled. The read uses no shell. Cancel to keep those files private. Each new review needs new consent. [Review and planning limits](security.md#skill-approvals) apply even to Trusted skills.

## Write your own

Save this as `SKILL.md` and import it, or put it in `~/.franki/skills/release-notes/` on the host.

```markdown
---
name: release-notes
description: Summarize shipped features and bug fixes in release notes.
---
Group changes under Features and Fixes. Explain the user impact in one sentence per change.
Ask for the change list if it is missing.
```

The folder name must match the name in the [Agent Skills format](https://agentskills.io/specification). Use up to 64 lowercase ASCII letters and digits with single hyphens between words. Include a description of up to 1,024 characters. Add supporting files under the skill folder, for example `references/style.md`. franki also discovers `~/.agents/skills/` on the host. The franki folder takes precedence. Existing folders are never updated by the importer.

Use UTF-8 text up to 64 KiB for SKILL.md and each readable reference. GitHub imports support a repository with SKILL.md at its root or an explicit folder on a simple branch, tag or commit. The repository ZIP must fit in 32 MiB. The chosen folder may contain up to 256 files totaling 8 MiB. Avoid hidden files, links and YAML aliases. Binary assets can be stored but the viewer displays text only.

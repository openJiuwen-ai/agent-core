# Agent Skills

Agent Skills are modular capability packages that provide an agent with specialized knowledge, workflows, and/or reusable resources. They enable domain-specific task execution while minimizing unnecessary context usage. Unlike general documentation, skills function as concise execution manuals designed for direct agent use.

## Skills Structure

A skill directory consists of:

```swift
skill-name/
├── SKILL.md (required)
├── scripts/ (optional)
├── references/ (optional)
└── assets/ (optional)
```

### SKILL.md (Required)

The SKILL.md file includes:

- YAML headers `name` and `description` (required)
  - `name` is a unique identifier for the skill
  - `description` defines the skill's purpose and lists a few trigger conditions
- YAML header `metadata.include_tools` (optional)
  - A space- or comma-separated list of tool names available once the skill is activated
  - Combined with `create_deep_agent`'s `tools` / `mcps` parameters, enables skill-gated on-demand tool disclosure (see [Skill-Gated Tool Disclosure](Skill-Gated%20Tool%20Disclosure.md))
- The rest of `SKILL.md` body (required), which includes:
  - Practical execution instructions
  - Detailed descriptions of how to utilize the skill
  - References to other script files, reference files, and asset files

### Optional Files

- `scripts/`
  - Contains longer scripts too lengthy to fit within `SKILL.md`
  - Can be executed without being viewed
- `references/`
  - Additional situational/niche knowledge that's loaded only when required
  - E.g. Extended documentation, schemas, or technical material.
- `assets/`
  - Static files designed to be used as-is
  - E.g. templates, images, font files, etc.

## Progressive Disclosure

Skills minimize context consumption through three loading layers:

- **Metadata** (~100 tokens)
  - `name` and `description` in the YAML header of `SKILL.md`
  - Always present in context
  - For skill trigger detection
- **Rest of the `SKILL.md` body**
  - Loaded only when the skill is triggered
  - Contains concise operational guidance
- **Referenced Resources** 
  - Accessed only when explicitly required
  - Prevents unnecessary context expansion

This layered approach ensures efficient context usage while preserving full capability depth. This design keeps the base prompt small while preserving access to deeper knowledge when needed.

## Lazy Skill Loading with a Directly Configured ReActAgent

Besides `register_skill()` below, you can reuse the Harness `SkillUseRail` with a directly configured `ReActAgent`. The rail provides the same skill discovery and on-demand loading used by Harness/CLI without requiring `DeepAgent`.

```python
from openjiuwen.harness.rails import SkillUseRail

skill_rail = SkillUseRail(
    skills_dir=str(skills_dir),
    skill_mode="auto_list",
    include_tools=False,
)
await agent.register_rail(skill_rail)
result = await agent.invoke({"query": "Use the domain-guide skill to summarize its release checklist."})
```

- `skill_mode="auto_list"` (default) registers `list_skill`. The model can inspect available skills and read their `SKILL.md` bodies on demand with `skill_tool`, keeping detailed domain knowledge out of the static prompt.
- `skill_mode="all"` injects all enabled skill entries into the system prompt and uses `skill_tool` to read their bodies; use it for a small, stable skill set. The current version does not have an `auto_load` mode.
- `include_tools=False` disables only the rail's fallback `read_file` and `bash` tools. The rail still registers `skill_tool` and `list_skill`, so existing service-side filesystem tools or a no-shell policy remain intact.
- Tools registered through the agent-level `tools` / `mcps` can be declared as skill-gated resources by the `metadata.include_tools` list in `SKILL.md`, pre-activated through the progressive-disclosure layer once the skill activates. See [Skill-Gated Tool Disclosure](Skill-Gated%20Tool%20Disclosure.md).
- Skill directories and changed `SKILL.md` files are scanned before invocation. The cache refreshes incrementally based on file modification times. Each skill requires its own directory and a YAML header containing `name` and `description`.

A directly configured `ReActAgent` uses `agent.invoke()`, not `Runner.run_agent()`. `SkillUseRail` reuses Harness capabilities without requiring `DeepAgent`; other `DeepAgentRail` implementations may require additional Harness lifecycle or context support.

The complete executable example and a synthetic skill are in `examples/skill_use/`. From the repository root, verify skill discovery and tool registration without calling an LLM or providing an API key:

```bash
python examples/skill_use/react_agent_lazy_skills.py --check
```

Set `MODEL_PROVIDER`, `API_BASE`, `API_KEY`, and `MODEL_NAME`, then omit `--check` to run with a real model. Set `SKILLS_DIR` to use your own skill root; otherwise, the example reads `skills/domain-guide/SKILL.md`.

# Agent Skills Example - Image Resize

This example uses Agent Skills to resize an image. This example demonstrates how to:
- Set up the Environment
- Create a ReActAgent
- Register Agent Skills to the ReActAgent from a local directory
- Run the ReActAgent

## Environment

Set up three directories: `skills`, `inputs`, `outputs`. Then, inside `.env`, set up:

- `SKILLS_DIR`: the file-path to the `skills` directory
- `FILES_BASE_DIR`: the file-path to the `inputs` directory
- `OUTPUT_DIR`: the file-path to the `outputs` directory

**Put the image you wish to resize inside the `inputs` directory.**

(Note that the `inputs` and `outputs` directories can be the same.)

```python
import os
import asyncio
from pathlib import Path

from dotenv import load_dotenv
from openjiuwen.core.common.logging import logger
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.skills import GitHubTree
from openjiuwen.core.sys_operation import SysOperationCard, OperationMode, LocalWorkConfig
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent import ReActAgent, ReActAgentConfig

async def main():
    # Load environment
    load_dotenv()

    skills_dir = Path(os.getenv("SKILLS_DIR", "")).expanduser().resolve()
    files_base_dir = os.getenv("FILES_BASE_DIR", str(Path(__file__).resolve().parent))
    output_dir = os.getenv("OUTPUT_DIR", "")
    max_iterations = int(os.getenv("MAX_ITERATIONS", 10))
```

- `skills_dir`: The directory containing Agent Skills folders
- `files_base_dir`: The directory containing user-provided files
  - E.g. `image.png`, an image to resize
- `output_dir`: The directory that the agent outputs to
- `max_iterations`: the maximum number of ReAct cycles for the agent. Default `10` cycles.

## Creating ReActAgent

Refer to **Agents/Build ReActAgent.md** for a more detailed walkthrough on creating ReActAgents. 

```python

async def main():
    # ...

    api_base = os.getenv("API_BASE", "")
    api_key = os.getenv("API_KEY", "")
    model_name = os.getenv("MODEL_NAME", "")
    model_provider = os.getenv("MODEL_PROVIDER", "")
    verify_ssl = os.getenv("LLM_SSL_VERIFY", "False")
    # Note: Set LLM_SSL_VERIFY to "True" during production

    # Create ReActAgent instance
    agent = ReActAgent(card=AgentCard(name="skill_agent", description="Skill Agent"))

    # Create ReActAgent's configurations
    system_prompt = (
        "You are an intelligent assistant.\n"
        f"All user-provided files are located at '{files_base_dir}'\n"
        f"Put all generated files into {output_dir}\n"
    )
```

SysOperation controls file-system, code-execution, and shell operations. `OperationMode` supports both `LOCAL` and `SANDBOX`: `OperationMode.LOCAL` runs code, commands, and file operations in the local environment, while `OperationMode.SANDBOX` routes them to an isolated sandbox. See [Sandbox](./Sandbox.md) for sandbox configuration. This example uses local mode.

```python
async def main():
    # ...

    sysop_card = SysOperationCard(
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(),
    )
    Runner.resource_mgr.add_sys_operation(sysop_card)
```

Then, create the ReActAgent config. Refer to **Agents/Build ReActAgent.md** for more information on ReActAgent configurations.

```python
async def main():
    # ...

    cfg = (ReActAgentConfig()
           .configure_model_client(
                provider=model_provider,
                api_key=api_key,
                api_base=api_base,
                model_name=model_name,
                verify_ssl=verify_ssl,
            )
           .configure_prompt_template([{"role": "system", "content": system_prompt}])
           .configure_max_iterations(max_iterations)
           .configure_context_engine(
                max_context_message_num=None,
                default_window_round_num=None
           )
        )
    cfg.sys_operation_id = sysop_card.id
    agent.configure(cfg)
```

## Register Skills

### Set up the Skills Directory

Create a `skills` folder if it doesn't already exist. Set the file path to the `skills` folder as `SKILLS_DIR` in `.env`.

### Automatically download skills from GitHub

You can use remote skills registration to directly download skills from GitHub to the local skills folder. 

**Note**: While it is possible to use `register_remote_skills` without a GitHub token, there is a small limit to the number of API calls per hour.

```python
github_token = os.getenv("GITHUB_TOKEN", "")

# Download image_resizer skill from GitHub
await agent.register_remote_skills(
    skills_dir=skills_dir, 
    github_tree=GitHubTree(
        repo_owner="dreamofapsychiccat",
        repo_name="remote-skills-test",
        tree_ref="HEAD",
        directory="skills/image_resizer",
    ), 
    token=github_token
)
```

See [the section on remote skills](#remote-skills) for more details on how to use remote skills. (Such as how to create a GitHub token)

### Add downloaded skills to ReActAgent

Call `agent.register_skill` on the skill directory to register the downloaded skills to the ReActAgent.

```python
async def main():
    # ...
    
    if skills_dir.exists():
        github_token = os.getenv("GITHUB_TOKEN", "")
        
        # Download image_resizer skill from GitHub
        await agent.register_remote_skills(
            skills_dir=skills_dir, 
            github_tree=GitHubTree(
                repo_owner="dreamofapsychiccat",
                repo_name="remote-skills-test",
                tree_ref="HEAD",
                directory="skills/image_resizer",
            ), 
            token=github_token
        )

        await agent.register_skill(str(skills_dir))
```

### Manual skill installation

Alternatively, you can manually add skill directories to the skills directory. Download the [image_resizer](https://github.com/dreamofapsychiccat/remote-skills-test/tree/main/skills) skill directory from GitHub. Ensure you move the entire `image_resizer` folder into the skills directory specified by `SKILLS_DIR` in `.env`.

Then, call `register_skill` on the skills directory to register the skills:

```python
async def main():
    # ...

    if skills_dir.exists():
        await agent.register_skill(str(skills_dir))
```


### Register Tools

To utilize Agent Skills, the ReActAgent needs access to the following system-operation tools:

- `read_file`: Reads file content (including `SKILL.md` and images to process)
- `execute_code`: Runs Python code
- `execute_cmd`: Runs a command in a Terminal/Shell

`register_skill` does **not** mount these tools automatically. After configuring the agent, fetch them from `SysOperation` and add them to `ability_manager`:

```python
async def main():
    # ...
    cfg.sys_operation_id = sysop_card.id
    agent.configure(cfg)

    # Mount sys_operation tools onto ability_manager for skill use
    for operation_name, tool_name in (
        ("fs", "read_file"),
        ("code", "execute_code"),
        ("shell", "execute_cmd"),
    ):
        tool_card = Runner.resource_mgr.get_sys_op_tool_cards(
            sys_operation_id=sysop_card.id,
            operation_name=operation_name,
            tool_name=tool_name,
        )
        if tool_card is not None:
            agent.ability_manager.add(tool_card)
```

## Run Agent

Run the agent by calling `Runner`'s `run_agent()` function with the agent and query as input:

```python
async def main():
    # ...

    # Run the agent
    query = f"Downscale the provided image inside the {files_base_dir} directory by 2x."

    res = await Runner.run_agent(
        agent=agent,
        inputs={"query": query, "conversation_id": "492"},
    )
    logger.info(res.get("output", res))
```

## Complete Code Example using Agent Skills

```python
import os
import asyncio
from pathlib import Path

from dotenv import load_dotenv
from openjiuwen.core.common.logging import logger
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.skills import GitHubTree
from openjiuwen.core.sys_operation import SysOperationCard, OperationMode, LocalWorkConfig
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent import ReActAgent, ReActAgentConfig


async def main():
    # Load environment
    load_dotenv()

    skills_dir = Path(os.getenv("SKILLS_DIR", "")).expanduser().resolve()
    files_base_dir = os.getenv("FILES_BASE_DIR", str(Path(__file__).resolve().parent))
    output_dir = os.getenv("OUTPUT_DIR", "")
    max_iterations = int(os.getenv("MAX_ITERATIONS", 10))

    api_base = os.getenv("API_BASE", "")
    api_key = os.getenv("API_KEY", "")
    model_name = os.getenv("MODEL_NAME", "")
    model_provider = os.getenv("MODEL_PROVIDER", "")
    verify_ssl = os.getenv("LLM_SSL_VERIFY", "False")

    # Create ReActAgent instance
    agent = ReActAgent(card=AgentCard(name="skill_agent", description="Skill Agent"))

    # Create ReActAgent's configurations
    system_prompt = (
        "You are an intelligent assistant.\n"
        f"All user-provided files are located at '{files_base_dir}'\n"
        f"Put all generated files into {output_dir}\n"
    )

    sysop_card = SysOperationCard(
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(),
    )
    Runner.resource_mgr.add_sys_operation(sysop_card)

    cfg = (ReActAgentConfig()
           .configure_model_client(
                provider=model_provider,
                api_key=api_key,
                api_base=api_base,
                model_name=model_name,
                verify_ssl=verify_ssl,
            )
           .configure_prompt_template([{"role": "system", "content": system_prompt}])
           .configure_max_iterations(max_iterations)
           .configure_context_engine(
                max_context_message_num=None,
                default_window_round_num=None
           )
        )
    cfg.sys_operation_id = sysop_card.id
    agent.configure(cfg)

    # Mount sys_operation tools onto ability_manager for skill use
    for operation_name, tool_name in (
        ("fs", "read_file"),
        ("code", "execute_code"),
        ("shell", "execute_cmd"),
    ):
        tool_card = Runner.resource_mgr.get_sys_op_tool_cards(
            sys_operation_id=sysop_card.id,
            operation_name=operation_name,
            tool_name=tool_name,
        )
        if tool_card is not None:
            agent.ability_manager.add(tool_card)

    # Add skills to the agent
    if skills_dir.exists():
        github_token = os.getenv("GITHUB_TOKEN", "")

        # Download image_resizer skill from GitHub
        await agent.register_remote_skills(
            skills_dir=skills_dir, 
            github_tree=GitHubTree(
                repo_owner="dreamofapsychiccat",
                repo_name="remote-skills-test",
                tree_ref="HEAD",
                directory="skills/image_resizer",
            ), 
            token=github_token
        )
        
        await agent.register_skill(str(skills_dir))

    # Run the agent
    query = f"Downscale the provided image inside the {files_base_dir} directory by 2x."

    res = await Runner.run_agent(
        agent=agent,
        inputs={"query": query, "conversation_id": "492"},
    )
    logger.info(res.get("output", res))


if __name__ == "__main__":
    asyncio.run(main())
```

# Other Features

## <a id="remote-skills"></a>Downloading and Registering Skills from GitHub

`agent.register_remote_skills()` takes 3 inputs:

- `skills_dir`: The location to download the skill to
- `GitHubTree`: An object denoting a directory tree on GitHub
  - `repo_owner`: The owner of the GitHub repo
  - `repo_name`: The name of the GitHub repo
  - `tree_ref`: The hash of a directory within the repo, or "HEAD" for the root of the repo. When in doubt, use "HEAD".
  - `directory`: Relative file-path with respect to `tree_ref`. Searches all files within `directory` for SKILL.md files and downloads their directories.
- `github_token`: A GitHub token capable of accessing public repositories.

To use remote skill registration, generate a GitHub token for viewing **Public repositories**. Navigate to [GitHub's token creation page](https://github.com/settings/personal-access-tokens) to create an access token. Alternatively navigate to GitHub → Settings → Developer Settings → Fine-grained tokens. Save the token in `.env` under the name `GITHUB_TOKEN`.

### Examples

To download the `image_resizer` skill from `dreamofapsychiccat`'s `remote-skills-test` GitHub repo, specify the path to the `image_resizer` skill as the `directory`:

```python
skills_dir = os.getenv("SKILLS_DIR", "")
github_token = os.getenv("GITHUB_TOKEN", "")

await agent.register_remote_skills(
    skills_dir=skills_dir, 
    github_tree=GitHubTree(
        repo_owner="dreamofapsychiccat",
        repo_name="remote-skills-test",
        tree_ref="HEAD",
        directory="skills/image_resizer",
    ), 
    token=github_token
)
```

To download all skills from the `skills` directory on `dreamofapsychiccat`'s `remote-skills-test` GitHub repo:

```python
skills_dir = os.getenv("SKILLS_DIR", "")
github_token = os.getenv("GITHUB_TOKEN", "")

await agent.register_remote_skills(
    skills_dir=skills_dir, 
    github_tree=GitHubTree(
        repo_owner="dreamofapsychiccat",
        repo_name="remote-skills-test",
        tree_ref="HEAD",
        directory="skills", # Not just the image_resizer directory
    ), 
    token=github_token
)
```

**Warning**: GitHub search has a limit of 100,000 files (and a 7 MB size limit). If the repository contains more than 100,000 files and directories, the GitHub search will be truncated. Try repeating the search with a more specific `directory` parameter.

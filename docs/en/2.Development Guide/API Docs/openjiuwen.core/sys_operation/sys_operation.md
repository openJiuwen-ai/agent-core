# openjiuwen.core.sys_operation

## class OperationMode

Defines identifiers for different modes during system operation execution.

**Parameters**:

* **LOCAL**: Indicates that system operations are executed in a local environment.
* **SANDBOX** runs system operations through the configured sandbox provider.

## class LocalWorkConfig

Represents the local work environment configuration used when system operations are executed in a local environment.

**Parameters**:

* **shell_allowlist** (List[str], optional): Whitelist of allowed Shell command prefixes. Default value: `["echo", "ls", "dir", "cd", "pwd", "python", "python3", "pip", "pip3", "npm", "node", "git", "cat", "type", "mkdir", "md", "rm", "rd", "cp", "copy", "mv", "move", "grep", "find", "curl", "wget", "ps", "df", "ping"]`. If value is `None`, it means all Shell commands are allowed. Note that this does not meet security requirements, so it is not recommended to set it to `None`.
* **work_dir** (str, optional): Local working directory path. Default value: `None`.
* **shell_resource_limits** (ShellResourceLimits, optional): Memory limits for local Shell commands (foreground, streaming and background). Default value: `None`, meaning no limit. If a limit cannot be applied, the command is not run and an error is returned.

## class ShellResourceLimits

Resource policy for local Shell commands. It is set by the host and is not exposed to the model as a tool parameter.

**Parameters**:

* **tree_memory_bytes** (int, optional): Total memory limit for one command and all of its child processes. Linux uses a cgroup and requires `cgroup_parent`; Windows uses a Job Object and counts committed memory.
* **cgroup_parent** (str, optional): Linux only. Absolute path of a cgroup v1 memory directory or v2 directory that the deployment has made writable. Each command gets its own group below it. Limiting this directory itself caps the total memory of concurrent commands.
* **process_address_space_bytes** (int, optional): Linux only. Limits the virtual address space of each process through `RLIMIT_AS`; it does not limit the total of several processes. Node.js and Java reserve large amounts of virtual memory and may fail to start under a small value.

When the operating system stops such a command or denies it memory, because of `tree_memory_bytes`, a limit on `cgroup_parent` or host memory exhaustion, `memory_limit_exceeded` in the result is `True` and the reason and advice are appended to stderr. The exit code may still be 0.



## class SysOperationCard

```python
class SysOperationCard(BaseCard)
```

`SysOperationCard` is the data class for system operation configuration card, inheriting from `BaseCard`.

**Parameters**:

* **mode** ([OperationMode](#class-operationmode), optional): Execution mode. Default value: `OperationMode.LOCAL`.
* **work_config** ([LocalWorkConfig](#class-localworkconfig), optional): Local work configuration. Default value: `None`.
* **gateway_config** defaults to `None`. For `OperationMode.SANDBOX`, supply a gateway configuration with a launcher for the selected provider. [SandboxGatewayConfig](./sandbox/sandbox_config.md#class-sandboxgatewayconfig)



### staticmethod generate_tool_id

```python
staticmethod generate_tool_id(card_id: str, op_type: str, method_name: str) -> str
```

Generates a unique identifier for a system operation tool.

**Parameters**:

* **card_id** (str): The ID of the operation card.
* **op_type** (str): Operation type, such as `"fs"`, `"shell"`, `"code"`, etc.
* **method_name** (str): The specific method name.

**Returns**:

**str**, the tool ID string in the format `"{card_id}.{op_type}.{method_name}"`.

**Example**:

```python
>>> tool_id = SysOperationCard.generate_tool_id("sys_op", "fs", "read_file")
>>> print(tool_id)
'sys_op.fs.read_file'
```

## class SysOperation

```python
class SysOperation(card: SysOperationCard)
```

System operation entry class, providing access to file, code, and Shell operations.

**Parameters**:

* **card** ([SysOperationCard](#class-sysoperationcard)): System operation configuration card.

### fs

```python
fs() -> BaseFsOperation
```

Get file system operation instance.

**Returns**:

**[BaseFsOperation](./fs.md#class-basefsoperation)**, corresponding file system operation instance.

### code

```python
code() -> BaseCodeOperation
```

Get code execution operation instance.

**Returns**:

**[BaseCodeOperation](./code.md#class-basecodeoperation)**, corresponding code execution operation instance.

### shell

```python
shell() -> BaseShellOperation
```

Get Shell execution operation instance.

**Returns**:

**[BaseShellOperation](./shell.md#class-baseshelloperation)**, corresponding Shell execution operation instance.

**Example**:

```python
>>> import asyncio
>>> from openjiuwen.core.sys_operation.sys_operation import SysOperation,
... SysOperationCard, OperationMode, LocalWorkConfig
>>> 
>>> async def main() -> None:
...     # 1. Initialize configuration (local mode)
...     # Set working directory and configure allowed Shell command whitelist
...     config = LocalWorkConfig(
...         work_dir="./workspace",
...         shell_allowlist=["echo", "ls", "dir", "python"]
...     )
...     
...     # 2. Create SysOperation instance
...     card = SysOperationCard(mode=OperationMode.LOCAL, work_config=config)
...     sys_op = SysOperation(card)
... 
...     # 3. File system operations (FS)
...     print("--- File System Operations ---")
...     fs = sys_op.fs()
...     
...     # Write file
...     # Note: If directory does not exist, write_file will try to automatically create parent directories
...     write_res = await fs.write_file("test.txt", "Hello openJiuwen!",
...         mode="text")
...     if write_res.code == 0:
...         print(f"Write successful: {write_res.data.path}")
...     else:
...         print(f"Write failed: {write_res.message}")
...     
...     # Read file
...     read_res = await fs.read_file("test.txt", mode="text")
...     if read_res.code == 0:
...         print(f"File content: {read_res.data.content}")
... 
...     # 4. Code execution operations (Code)
...     print("\n--- Code Execution Operations ---")
...     code_op = sys_op.code()
...     
...     # Execute Python code
...     code = "print('Hello from Code Operation')"
...     code_res = await code_op.execute_code(code, language="python")
...     if code_res.code == 0:
...         print(f"Code output: {code_res.data.stdout.strip()}")
...     else:
...         print(f"Code execution failed: {code_res.message}")
... 
...     # 5. Shell command operations (Shell)
...     print("\n--- Shell Command Operations ---")
...     shell_op = sys_op.shell()
...     
...     # Execute Shell command
...     # Note: Command must be allowed in shell_allowlist
...     shell_res = await shell_op.execute_cmd(
...         "echo Hello from Shell Operation")
...     if shell_res.code == 0:
...         print(f"Shell output: {shell_res.data.stdout.strip()}")
...     else:
...         print(f"Shell execution failed: {shell_res.message}")
... 
>>> if __name__ == "__main__":
...     asyncio.run(main())
--- File System Operations ---
Write successful: <actual file path>
File content: Hello openJiuwen!
--- Code Execution Operations ---
Code output: Hello from Code Operation
--- Shell Command Operations ---
Shell output: Hello from Shell Operation
```

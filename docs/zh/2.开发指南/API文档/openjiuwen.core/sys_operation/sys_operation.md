# openjiuwen.core.sys_operation

## class OperationMode

定义了系统操作执行过程中不同模式的标识。

**参数**：

* **LOCAL**：表示系统操作在本地环境中执行。
* **SANDBOX** 通过配置的沙箱提供者执行系统操作。

## class LocalWorkConfig

表示系统操作在本地环境中执行所使用的本地工作环境配置。

**参数**：

* **shell_allowlist**(List[str], 可选)：允许执行的Shell命令前缀白名单。默认值：`["echo", "ls", "dir", "cd", "pwd", "python", "python3", "pip", "pip3", "npm", "node", "git", "cat", "type", "mkdir", "md", "rm", "rd", "cp", "copy", "mv", "move", "grep", "find", "curl", "wget", "ps", "df", "ping"]`。如果值为`None`，表示允许执行所有Shell命令，需要注意，这是不满足安全要求的，所以不建议设置为`None`。
* **work_dir**(str, 可选)：本地工作目录路径。默认值：`None`。
* **shell_resource_limits**(ShellResourceLimits, 可选)：本地 Shell 命令（前台、流式、后台）的内存限制。默认值：`None`，表示不限制。限制无法施加时命令不会执行，并返回错误。

## class ShellResourceLimits

本地 Shell 命令的资源策略，由宿主配置，不作为工具参数提供给模型。

**参数**：

* **tree_memory_bytes**(int, 可选)：单次命令及其全部子进程的内存总上限。Linux 使用 cgroup，必须同时设置 `cgroup_parent`；Windows 使用 Job Object，按提交内存计算。
* **cgroup_parent**(str, 可选)：仅 Linux。由部署侧授权写入的 cgroup v1 memory 目录或 v2 目录的绝对路径，每次命令在其下单独建组。对该目录本身设置上限，可约束并发命令的总内存。
* **process_address_space_bytes**(int, 可选)：仅 Linux。通过 `RLIMIT_AS` 限制每个进程的虚拟地址空间，不限制多个进程的总量。Node.js、Java 会预留大量虚拟内存，设置过小可能无法启动。

命令因 `tree_memory_bytes`、`cgroup_parent` 目录上限或宿主机内存不足被系统终止或拒绝分配时，结果的 `memory_limit_exceeded` 为 `True`，标准错误中会附加原因和处理建议。命令退出码可能仍为 0。

## class SysOperationCard

```python
class SysOperationCard(BaseCard)
```

`SysOperationCard`是系统操作配置卡片的数据类，继承于`BaseCard`。

**参数**：

* **mode**([OperationMode](#class-operationmode), 可选)：运行模式。默认值：`OperationMode.LOCAL`。
* **work_config**([LocalWorkConfig](#class-localworkconfig), 可选)：本地工作配置。默认值：`None`。
* **gateway_config** 默认为 `None`。使用 `OperationMode.SANDBOX` 时，请传入沙箱网关配置，并为所选提供者配置启动器。 [SandboxGatewayConfig](./sandbox/sandbox_config.md#class-sandboxgatewayconfig)

### staticmethod generate_tool_id

```python
staticmethod generate_tool_id(card_id: str, op_type: str, method_name: str) -> str
```

生成系统操作工具的唯一标识符。

**参数**：

* **card_id**(str)：操作卡片的ID。
* **op_type**(str)：操作类型，如`"fs"`、`"shell"`、`"code"`等。
* **method_name**(str)：具体的方法名称。

**返回**：

**str**，格式为`"{card_id}.{op_type}.{method_name}"`的工具ID字符串。

**样例**：

```python
>>> tool_id = SysOperationCard.generate_tool_id("sys_op", "fs", "read_file")
>>> print(tool_id)
'sys_op.fs.read_file'
```

## class SysOperation

```python
class SysOperation(card: SysOperationCard)
```

系统操作入口类，提供对文件、代码和Shell操作的访问。

**参数**：

* **card**([SysOperationCard](#class-sysoperationcard))：系统操作配置卡片。

### fs

```python
fs() -> BaseFsOperation
```

获取文件系统操作实例。

**返回**：

**[BaseFsOperation](./fs.md#class-basefsoperation)**，对应的文件系统操作实例。

### code

```python
code() -> BaseCodeOperation
```

获取代码执行操作实例。

**返回**：

**[BaseCodeOperation](./code.md#class-basecodeoperation)**，对应的代码执行操作实例。

### shell

```python
shell() -> BaseShellOperation
```

获取Shell执行操作实例。

**返回**：

**[BaseShellOperation](./shell.md#class-baseshelloperation)**，对应的Shell执行操作实例。

**样例：**

```python
>>> import asyncio
>>> from openjiuwen.core.sys_operation.sys_operation import SysOperation,
... SysOperationCard, OperationMode, LocalWorkConfig
>>> 
>>> async def main():
...     # 1. 初始化配置（本地模式）
...     # 设置工作目录并配置允许的 Shell 命令白名单
...     config = LocalWorkConfig(
...         work_dir="./workspace",
...         shell_allowlist=["echo", "ls", "dir", "python"]
...     )
...     
...     # 2. 创建 SysOperation 实例
...     card = SysOperationCard(mode=OperationMode.LOCAL, work_config=config)
...     sys_op = SysOperation(card)
... 
...     # 3. 文件系统操作 (FS)
...     print("--- 文件系统操作 ---")
...     fs = sys_op.fs()
...     
...     # 写入文件
...     # 注意：如果目录不存在，write_file 会尝试自动创建父目录
...     write_res = await fs.write_file("test.txt", "Hello openJiuwen!",
...         mode="text")
...     if write_res.code == 0:
...         print(f"写入成功: {write_res.data.path}")
...     else:
...         print(f"写入失败: {write_res.message}")
...     
...     # 读取文件
...     read_res = await fs.read_file("test.txt", mode="text")
...     if read_res.code == 0:
...         print(f"文件内容: {read_res.data.content}")
... 
...     # 4. 代码执行操作 (Code)
...     print("\n--- 代码执行操作 ---")
...     code_op = sys_op.code()
...     
...     # 执行 Python 代码
...     code = "print('Hello from Code Operation')"
...     code_res = await code_op.execute_code(code, language="python")
...     if code_res.code == 0:
...         print(f"代码输出: {code_res.data.stdout.strip()}")
...     else:
...         print(f"代码执行失败: {code_res.message}")
... 
...     # 5. Shell 命令操作 (Shell)
...     print("\n--- Shell 命令操作 ---")
...     shell_op = sys_op.shell()
...     
...     # 执行 Shell 命令
...     # 注意：命令必须在 shell_allowlist 中允许
...     shell_res = await shell_op.execute_cmd(
...         "echo Hello from Shell Operation")
...     if shell_res.code == 0:
...         print(f"Shell 输出: {shell_res.data.stdout.strip()}")
...     else:
...         print(f"Shell 执行失败: {shell_res.message}")
... 
>>> if __name__ == "__main__":
...     asyncio.run(main())
--- 文件系统操作 ---
写入成功: <实际文件路径>
文件内容: Hello openJiuwen!
--- 代码执行操作 ---
代码输出: Hello from Code Operation
--- Shell 命令操作 ---
Shell 输出: Hello from Shell Operation
```


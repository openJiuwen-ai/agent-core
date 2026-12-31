
from openjiuwen.core.foundation.llm import UserMessage, AssistantMessage, ToolMessage, ToolCall, SystemMessage
from openjiuwen.core.foundation.prompt import PromptTemplate
from openjiuwen.core.foundation.prompt.assemble.assembler import PromptAssembler
from openjiuwen.core.foundation.prompt.assemble.variables.dictable import DictableVariable
from openjiuwen.core.foundation.prompt.assemble.variables.variable import Variable
from openjiuwen.core.foundation.prompt.assemble.variables.textable import TextableVariable


class TestPromptAssemble:
    @staticmethod
    def assert_equal(left, right):
        assert left == right

    def test_textable_variable(self):
        # Empty placeholder is kept as literal text with a warning (no exception)
        var_empty = TextableVariable(text="{{}}")
        self.assert_equal([], var_empty.input_keys)
        self.assert_equal("{{}}", var_empty.eval())

        # Test single placeholder
        var1 = TextableVariable(text="{{x}}")
        self.assert_equal(["x"], var1.input_keys)
        self.assert_equal("default", var1.name)
        self.assert_equal("1", var1.eval(x="1"))

        # Test multiple placeholders
        var2 = TextableVariable(text="{{x}}{{y}}")
        self.assert_equal(["x", "y"], var2.input_keys)
        self.assert_equal("12", var2.eval(x="1", y="2"))
        self.assert_equal("12", var2.value)

    def test_textable_variables(self):
        # Duplicate test (can be retained or deleted) - retained and optimized here
        var_empty = TextableVariable(text="{{}}")
        self.assert_equal([], var_empty.input_keys)
        self.assert_equal("{{}}", var_empty.eval())
        var1 = TextableVariable(text="{{x}}")
        self.assert_equal(["x"], var1.input_keys)
        self.assert_equal("default", var1.name)

        var2 = TextableVariable(text="{{x}}{{y}}")
        self.assert_equal({"x", "y"}, set(var2.input_keys))
        self.assert_equal("12", var2.eval(x="1", y="2"))
        self.assert_equal("12", var2.value)

    def test_initialization(self):
        # Test standard placeholders ({{}} format)
        text = "You're an expert in the domain of {{domain}}"
        var = TextableVariable(text=text, name="role")
        self.assert_equal(text, var.text)
        self.assert_equal("role", var.name)
        self.assert_equal(["domain"], var.input_keys)
        self.assert_equal(["domain"], var.placeholders)

        # Test nested placeholders
        text = "Hello, {{user.name}}"  # Change to {{}} format, or specify prefix="{", suffix="}"
        var = TextableVariable(text=text)
        self.assert_equal(["user"], var.input_keys)
        self.assert_equal(["user.name"], var.placeholders)

        # Empty placeholder (<<>>) is kept as literal text with a warning
        text = "Hello, <<>>!"
        var_empty = TextableVariable(text=text, prefix="<<", suffix=">>")
        self.assert_equal([], var_empty.input_keys)
        self.assert_equal("Hello, <<>>!", var_empty.eval())

    def test_update(self):
        # Test normal placeholder replacement
        text = "You're an expert in the domain of {{domain}}."
        var = TextableVariable(text=text)
        var.update(domain="science")
        self.assert_equal("You're an expert in the domain of science.", var.value)

        # Test numeric type replacement
        text = "This value is {{value}}."
        var = TextableVariable(text=text)
        var.update(value=42)
        self.assert_equal("This value is 42.", var.value)

        # Test nested placeholder replacement
        text = "Hello, {{user.name}}!"
        var = TextableVariable(text=text)
        var.update(user={"name": "Alice"})
        self.assert_equal("Hello, Alice!", var.value)

    def test_eval(self):
        # Test normal placeholder eval
        text = "You're an expert in the domain of {{domain}}."
        var = TextableVariable(text=text)
        result = var.eval(domain="science")
        self.assert_equal("You're an expert in the domain of science.", result)

        # Test nested placeholder eval
        text = "Hello, {{user.name}}!"
        var = TextableVariable(text=text)
        result = var.eval(user={"name": "Alice"})
        self.assert_equal("Hello, Alice!", result)

        # Test multiple placeholders eval
        text = "{{greeting}}, {{user.name}}! You have {{count}} messages."
        var = TextableVariable(text=text)
        result = var.eval(greeting="Hi", user={"name": "Bob"}, count=3)
        self.assert_equal("Hi, Bob! You have 3 messages.", result)

    def test_variable_initialization(self):
        # Test Variable class initialization
        var = Variable(name="test_var", input_keys=["key1", "key2"])
        self.assert_equal("test_var", var.name)
        self.assert_equal(["key1", "key2"], var.input_keys)
        self.assert_equal("", var.value)  # Initial value is empty string

        # Test case where input_keys is None
        var = Variable(name="test_var", input_keys=None)
        assert var.input_keys is None

    def test_prepare_inputs(self):
        # Test Variable's _prepare_inputs method
        var = Variable(name="test_var", input_keys=["key1", "key2"])
        input_kwargs = var.prepare_inputs(key1="value1", key2="value2")
        self.assert_equal({"key1": "value1", "key2": "value2"}, input_kwargs)

        # Test redundant parameters are filtered out
        input_kwargs = var.prepare_inputs(key1="v1", key2="v2", key3="v3")
        self.assert_equal({"key1": "v1", "key2": "v2"}, input_kwargs)

    def test_variable_eval(self):
        # Test eval method of custom Variable subclass
        class MockVariable(Variable):
            def update(self, **kwargs):
                self.value = kwargs.get("key1", "") + kwargs.get("key2", "")

        var = MockVariable(name="test_var", input_keys=["key1", "key2"])
        result = var.eval(key1="value1", key2="value2")
        self.assert_equal("value1value2", result)

    def test_assemble(self):
        # 1. Test string template (using non-default placeholder ${}$)
        asm1 = PromptAssembler(
            prompt_template_content="`#system#`${role}$`#user#`${memory}$",
            placeholder_prefix="${",  # Specify placeholder prefix
            placeholder_suffix="}$",  # Specify placeholder suffix
            role=TextableVariable(
                text="你是一个精通${domain}$领域的问答助手。",
                prefix="${",
                suffix="}$"
            )
        )
        self.assert_equal({"domain", "memory"}, set(asm1.input_keys))
        assembled_result = asm1.prompt_assemble(
            memory=[{"role": "user", "content": "我是谁"}],
            domain="科学"
        )
        self.assert_equal(
            "`#system#`你是一个精通科学领域的问答助手。`#user#`[{'role': 'user', 'content': '我是谁'}]",
            assembled_result
        )

        asm2 = PromptAssembler(
            prompt_template_content="`#system#`{role}`#user#`{memory}",
            placeholder_prefix="{",  # Specify placeholder prefix
            placeholder_suffix="}",  # Specify placeholder suffix
            role=TextableVariable(
                text="你是一个精通{domain}领域的问答助手。",
                prefix="{",
                suffix="}"
            )
        )
        self.assert_equal({"domain", "memory"}, set(asm2.input_keys))
        assembled_result = asm2.prompt_assemble(
            memory=[{"role": "user", "content": "我是谁"}],
            domain="天文"
        )
        self.assert_equal(
            "`#system#`你是一个精通天文领域的问答助手。`#user#`[{'role': 'user', 'content': '我是谁'}]",
            assembled_result
        )

        # 3. Test BaseMessage type template content
        template = PromptTemplate(content=[
            UserMessage(content="Hi, {{user_inputs}}"),
            AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(type="test", name="func", arguments="x", id="test")
                ]
            ),
            ToolMessage(tool_call_id="test", content=[])
        ])
        asm3 = PromptAssembler(
            prompt_template_content=template.content,
            user_inputs=TextableVariable(text="张三")  # No placeholders, input_keys is empty
        )
        self.assert_equal([], asm3.input_keys)  # No variables need to be filled
        assembled_template = asm3.prompt_assemble()

        self.assert_equal(len(assembled_template), len(template.content))
        self.assert_equal(UserMessage(content="Hi, 张三"), assembled_template[0])
        self.assert_equal(template.content[1], assembled_template[1])
        self.assert_equal(template.content[2], assembled_template[2])

    def test_template_format(self):
        # 1. Test string template format (complete variable filling)
        template = PromptTemplate(
            content="`#system#`你是一个精通{{domain}}领域的问答助手`#user#`{{memory}}"
        )
        formatted_template = template.format({"memory": [{"role": "user", "content": "你是谁"}], "domain": "数学"})
        messages = formatted_template.to_messages()

        self.assert_equal(
            messages,
            [UserMessage(
                content="`#system#`你是一个精通数学领域的问答助手`#user#`[{'role': 'user', 'content': '你是谁'}]")]
        )

        # 2. Test partial variable filling (only pass memory, retain domain placeholder)
        template2 = PromptTemplate(
            content="`#system#`你是一个精通{{domain}}领域的问答助手`#user#`{{memory}}"
        )
        template2 = template2.format({"memory": [{"role": "user", "content": "你是谁"}]})
        self.assert_equal(
            "`#system#`你是一个精通{{domain}}领域的问答助手`#user#`[{'role': 'user', 'content': '你是谁'}]",
            template2.content
        )

        # 3. Test filling remaining variables (supplement domain to complete all replacements)
        template2 = template2.format({"domain": "数学"})
        self.assert_equal(
            "`#system#`你是一个精通数学领域的问答助手`#user#`[{'role': 'user', 'content': '你是谁'}]",
            template2.content
        )

        # 4. Test template with BaseMessage list format (multiple messages + multiple variables)
        template3 = PromptTemplate(
            content=[
                UserMessage(content="Hello {{name}}!"),
                AssistantMessage(content="I'm your assistant for {{domain}}.")
            ]
        )
        formatted3 = template3.format({"name": "Alice", "domain": "AI"})
        messages3 = formatted3.to_messages()

        self.assert_equal(2, len(messages3))
        self.assert_equal(UserMessage(content="Hello Alice!"), messages3[0])
        self.assert_equal(AssistantMessage(content="I'm your assistant for AI."), messages3[1])

        # Test keywords as None/empty dictionary (return deep copy of original template)
        template4 = PromptTemplate(card=None, content="Hello {{name}}")
        # Keywords is None
        template4_copy1 = template4.format()
        self.assert_equal(template4.content, template4_copy1.content)

        # Keywords is empty dictionary
        template4_copy2 = template4.format({})
        self.assert_equal(template4.content, template4_copy2.content)

        # Test passing redundant keywords
        template5 = PromptTemplate(card=None, content="Hi {{name}}")
        formatted5 = template5.format({"name": "Bob", "age": 20})
        self.assert_equal("Hi Bob", formatted5.content)

    def test_template_format_resolves_nested_input(self):
        template = PromptTemplate(content="Hello {{user.name}} from {{user.profile.city}}.")
        formatted = template.format({"user": {"name": "Ada", "profile": {"city": "London"}}})

        assert formatted.to_messages() == [UserMessage(content="Hello Ada from London.")]
        assert template.content == "Hello {{user.name}} from {{user.profile.city}}."

    def test_template_format_resolves_nested_input_in_message_parts(self):
        template = PromptTemplate(content=[
            UserMessage(content=[{"type": "text", "text": "{{user.name}} ({{user}})"}]),
        ])
        user = {"name": "Ada"}

        formatted = template.format({"user": user})

        assert formatted.to_messages() == [
            UserMessage(content=[{"type": "text", "text": f"Ada ({user})"}]),
        ]

    def test_dictable_variable_initialization(self):
        data = {"text": "Hello {{name}}", "info": {"age": "{{age}}"}}
        var = DictableVariable(data=data)
        self.assert_equal({"name", "age"}, set(var.input_keys))
        self.assert_equal({"name", "age"}, set(var.placeholders))

        data2 = [{"type": "text", "content": "{{user.profile.name}}"}]
        var2 = DictableVariable(data=data2)
        self.assert_equal(["user"], var2.input_keys)
        self.assert_equal(["user.profile.name"], var2.placeholders)

        data3 = {"key": "{{}}"}
        var3 = DictableVariable(data=data3)
        self.assert_equal([], var3.input_keys)
        self.assert_equal({"key": "{{}}"}, var3.eval())

    def test_dictable_variable_update(self):
        data = {
            "message": "Hi {{user}}",
            "details": {
                "id": 101,
                "tag": "{{tag}}"
            }
        }
        var = DictableVariable(data=data)
        result = var.update(user="Alice", tag="VIP")
        expected = {
            "message": "Hi Alice",
            "details": {
                "id": 101,
                "tag": "VIP"
            }
        }
        self.assert_equal(expected, result)
        self.assert_equal(expected, var.value)

        data2 = [
            {"type": "text", "text": "{{query}}"},
            {"type": "image_url", "image_url": {"url": "{{url}}"}}
        ]
        var2 = DictableVariable(data=data2)
        result2 = var2.update(query="What is this?", url="http://example.com/1.jpg")
        expected2 = [
            {"type": "text", "text": "What is this?"},
            {"type": "image_url", "image_url": {"url": "http://example.com/1.jpg"}}
        ]
        self.assert_equal(expected2, result2)

    def test_dictable_variable_nested_obj(self):
        data = {"info": "Author is {{author.name}}"}
        var = DictableVariable(data=data)

        var.update(author={"name": "Bob"})
        self.assert_equal({"info": "Author is Bob"}, var.value)

        class Author:
            name = "Charlie"

        var.update(author=Author())
        self.assert_equal({"info": "Author is Charlie"}, var.value)

    def test_dict_template_integration(self):
        template_content = [
            SystemMessage(content="You are a helper."),
            UserMessage(content=[
                {"type": "text", "text": "Describe this: {{query}}"},
                {"type": "image_url", "image_url": {"url": "{{image_url}}"}}
            ])
        ]
        template = PromptTemplate(content=template_content)

        formatted_template = template.format({
            "query": "a cute cat",
            "image_url": "https://picsum.photos/200"
        })

        messages = formatted_template.to_messages()

        self.assert_equal(2, len(messages))

        self.assert_equal("You are a helper.", messages[0].content)

        expected_user_content = [
            {"type": "text", "text": "Describe this: a cute cat"},
            {"type": "image_url", "image_url": {"url": "https://picsum.photos/200"}}
        ]
        self.assert_equal(expected_user_content, messages[1].content)

    def test_dictable_variable_non_string_log(self):
        data = {"count": "Total: {{num}}"}
        var = DictableVariable(data=data)

        var.update(num=100)
        self.assert_equal({"count": "Total: 100"}, var.value)

        var.update(num=True)
        self.assert_equal({"count": "Total: True"}, var.value)

    def test_dotted_placeholder_template_format(self):
        # Dotted placeholder rendered through the full PromptTemplate.format path
        template = PromptTemplate(content="Hello, {{user.name}}!")
        formatted = template.format({"user": {"name": "Alice"}})
        self.assert_equal("Hello, Alice!", formatted.content)

        # Multi-level dotted placeholder
        template2 = PromptTemplate(content="Hi {{user.profile.name}}, welcome to {{user.city}}")
        formatted2 = template2.format({"user": {"profile": {"name": "Bob"}, "city": "Paris"}})
        self.assert_equal("Hi Bob, welcome to Paris", formatted2.content)

        # Dotted placeholder in message-list template content
        template3 = PromptTemplate(content=[UserMessage(content="Hello {{user.name}}!")])
        formatted3 = template3.format({"user": {"name": "Carol"}})
        self.assert_equal([UserMessage(content="Hello Carol!")], formatted3.to_messages())

    def test_dotted_placeholder_prompt_assemble(self):
        # Dotted placeholder through PromptAssembler directly
        assembler = PromptAssembler(prompt_template_content="Hello, {{user.name}}!")
        result = assembler.prompt_assemble(user={"name": "Alice"})
        self.assert_equal("Hello, Alice!", result)

        # Mixed template: plain and dotted placeholders sharing the same key;
        # behaves the same as using TextableVariable directly
        assembler2 = PromptAssembler(prompt_template_content="{{user}} / {{user.name}}")
        result2 = assembler2.prompt_assemble(user={"name": "Alice"})
        self.assert_equal("{'name': 'Alice'} / Alice", result2)

    def test_plain_placeholder_not_regressed(self):
        # Plain (non-dotted) placeholders keep their behavior through format
        template = PromptTemplate(content="Hello {{name}} and {{role}}")
        formatted = template.format({"name": "Alice", "role": "admin"})
        self.assert_equal("Hello Alice and admin", formatted.content)

        # Partial filling keeps the unfilled placeholder untouched
        formatted2 = template.format({"name": "Alice"})
        self.assert_equal("Hello Alice and {{role}}", formatted2.content)

        # Plain placeholder through PromptAssembler with an explicit variable
        assembler = PromptAssembler(prompt_template_content="Hi {{name}}", name=TextableVariable(text="Bob"))
        self.assert_equal("Hi Bob", assembler.prompt_assemble())

class TestMissingPlaceholderWarning:
    def test_missing_placeholder_is_reported_and_left_unreplaced(self, monkeypatch):
        warnings = []
        monkeypatch.setattr(
            "openjiuwen.core.foundation.prompt.assemble.assembler.prompt_logger",
            type("_Logger", (), {"warning": staticmethod(lambda *a, **k: warnings.append((a, k)))})(),
        )

        template = PromptTemplate(name="demo", content="Hello {{name}}, answer {{query}}")
        result = template.format({"name": "Alice"})

        assert result.content == "Hello Alice, answer {{query}}"
        assert len(warnings) == 1
        assert warnings[0][0][1] == ["query"]

    def test_all_placeholders_provided_logs_nothing(self, monkeypatch):
        warnings = []
        monkeypatch.setattr(
            "openjiuwen.core.foundation.prompt.assemble.assembler.prompt_logger",
            type("_Logger", (), {"warning": staticmethod(lambda *a, **k: warnings.append((a, k)))})(),
        )

        template = PromptTemplate(name="demo", content="Hello {{name}}")
        result = template.format({"name": "Alice"})

        assert result.content == "Hello Alice"
        assert warnings == []

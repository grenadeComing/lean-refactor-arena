# File: the common shape of a tool: a name, a description and JSON parameters (sent to the model as the tool's
# definition), and run().

from abc import ABC, abstractmethod


# this is for: the base class every tool extends.
class BaseTool(ABC):
    # this is for: the tool definition in the format the chat API expects.
    def spec(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    # this is for: running the tool (each tool implements it).
    @abstractmethod
    def run(self, **kwargs) -> dict:
        pass

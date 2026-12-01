import re

from app.db.models import Agent, ConversationGrant, Room

META_TOOLS = {"plan_steps", "update_step", "ask_clarification", "dispatch_subtasks"}


class PermissionPolicy:
    def __init__(self, db=None):
        self.db = db

    def current_agent(self, agent):
        return (self.db.get(Agent, agent.id) if self.db else None) or agent

    @staticmethod
    def readonly_shell(arguments):
        command = arguments.get("command", "").strip()
        # Deliberately small: no shell operators, substitution, command aliases or arbitrary flags.
        return bool(re.fullmatch(r"(?:pwd|whoami|ver|ls|dir|nvidia-smi(?:\s+-L)?)", command, re.I))

    def requires_approval(self, agent, tool, arguments, context):
        agent = self.current_agent(agent)
        room_id = (context or {}).get("room_id")
        if (
            self.db
            and room_id
            and self.db.list(
                ConversationGrant,
                ConversationGrant.room_id == room_id,
                ConversationGrant.agent_id == agent.id,
                ConversationGrant.tool_name == tool.name,
            )
        ):
            return False
        room = self.db.get(Room, room_id) if (self.db and room_id) else None
        room_mode = room.permission_mode if room else None
        if room_mode == "full_access":
            return False
        if room_mode == "ask_for_approval":
            return tool.name not in META_TOOLS
        if room_mode == "approve_for_me":
            if tool.name == "run_shell" and self.readonly_shell(arguments):
                return False
            return tool.policy == "ask"
        mode = agent.permission_mode
        if mode == "full_access":
            return False
        if mode == "approve_for_me" and tool.name == "run_shell" and self.readonly_shell(arguments):
            return False
        if mode is None and agent.autonomy == "ask_first":
            return True
        return tool.policy == "ask"

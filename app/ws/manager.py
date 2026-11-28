import asyncio
from fastapi.encoders import jsonable_encoder


class ConnectionManager:
    def __init__(self):
        self.rooms = {}

    async def connect(self, room_id, socket):
        await socket.accept()
        queue = asyncio.Queue(maxsize=256)
        self.rooms.setdefault(room_id, {})[socket] = queue
        return queue

    def disconnect(self, room_id, socket):
        self.rooms.get(room_id, {}).pop(socket, None)
        if not self.rooms.get(room_id):
            self.rooms.pop(room_id, None)

    async def broadcast(self, room_id, event):
        payload = jsonable_encoder(event)
        for socket, queue in list(self.rooms.get(room_id, {}).items()):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # Slow clients reconnect and reload the persisted state.
                self.disconnect(room_id, socket)
                asyncio.create_task(socket.close(code=1013))

    async def broadcast_all(self, event):
        for room_id in list(self.rooms):
            await self.broadcast(room_id, event)

"""本地记忆筛选与整理。过期内容退出召回，由 /dream 核对，不按时间直接删用户文件。"""
from hashlib import sha256

from privacy import redact
from settings import env_int
from . import store


def audit(headers):
    bodies, topics, notes = {}, {}, []
    for h in headers:
        text = store.read_memory(h.path)
        if not text:
            continue
        digest = sha256(text.strip().encode()).digest()
        if digest in bodies:
            notes.append(f"重复候选，合并前请核对全文 {h.filename} 和 {bodies[digest]}")
        elif (h.type, h.name) in topics:
            other = topics[h.type, h.name]
            notes.append(f"同主题内容可能冲突 {h.filename} 和 {other}，先核对日期和用户陈述")
        if store.age_days(h.mtime) > env_int("MEMORY_TTL_DAYS", 365):
            notes.append(f"已过期 {h.filename}，确认失效后再移除")
        topics[h.type, h.name] = h.filename
        bodies[digest] = h.filename
    return redact("\n".join(notes)[:4000])


def candidates_for(headers, state):
    seen = {}
    for msg in reversed(state.history):
        name = (msg.metadata or {}).get("memory_file")
        if name and name not in seen and msg.parts:
            seen[name] = str(msg.parts[0].content)
    result = {}
    for header in headers:
        if store.age_days(header.mtime) > env_int("MEMORY_TTL_DAYS", 365):
            continue
        name = header.filename
        if name in state.surfaced_memories:
            if name not in seen:
                continue
            current = store.read_memory(header.path)
            if not current or seen[name].endswith(current + "\n</system-reminder>"):
                continue
        result[name] = header
    return result

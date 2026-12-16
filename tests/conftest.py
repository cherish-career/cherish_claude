import pytest

from cherish.config import Config
from cherish.runtime import Runtime


@pytest.fixture
def config(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    return Config(project, tmp_path / "home")


@pytest.fixture
async def app(config):
    answers = []
    output = []

    async def ask(label):
        output.append(label)
        return answers.pop(0) if answers else "n"

    agent = Runtime(config, output.append, ask)
    agent.answers = answers
    agent.output = output
    yield agent
    await agent.close()

import asyncio
import json

from ..config import environment
from ..safety.budget import ModelResult
from .base import InvalidOutput, Models, ProviderUnavailable, schema


class Bedrock:
    def __init__(self, model, client):
        self.model = model
        self.client = client
        self.force_tool = True

    async def generate(self, task, system, user, limit):
        options = dict(modelId=self.model, messages=[{"role": "user", "content": [{"text": user}]}],
                       system=[{"text": system}], inferenceConfig={"maxTokens": limit, "temperature": 0})
        if task == "extract":
            tool = {"name": "extract", "description": "Return the scheduling facts",
                    "inputSchema": {"json": schema()}}
            options["toolConfig"] = {"tools": [{"toolSpec": tool}]}
            if self.force_tool:
                options["toolConfig"]["toolChoice"] = {"tool": {"name": "extract"}}
        try:
            response = await asyncio.to_thread(self.client.converse, **options)
        except Exception as exc:
            error = getattr(exc, "response", {}).get("Error", {})
            reason = error.get("Code", type(exc).__name__)
            if reason == "ValidationException" and self.force_tool and "tool" in error.get("Message", "").lower():
                self.force_tool = False
                raise InvalidOutput("Provider declined the requested tool choice") from None
            if reason == "ResourceNotFoundException" and self.model.startswith("global."):
                self.model = "us." + self.model.removeprefix("global.")
                raise InvalidOutput("Regional inference profile required") from None
            raise ProviderUnavailable(f"Bedrock request failed ({reason})") from None
        content = response["output"]["message"]["content"]
        if task == "extract":
            inputs = [block["toolUse"].get("input") for block in content
                      if block.get("toolUse", {}).get("name") == "extract"]
            value = inputs[0] if len(inputs) == 1 else None
        else:
            value = "".join(block.get("text", "") for block in content)
        usage = response["usage"]
        return ModelResult(value, usage["inputTokens"], usage["outputTokens"])


class Secondary:
    def __init__(self, model, client):
        self.model = model
        self.client = client

    async def generate(self, task, system, user, limit):
        config = {"system_instruction": system, "max_output_tokens": limit, "temperature": 0,
                  "automatic_function_calling": {"disable": True}}
        if task == "extract":
            config.update(response_mime_type="application/json", response_json_schema=schema())
        try:
            response = await self.client.aio.models.generate_content(model=self.model, contents=user,
                                                                     config=config)
        except Exception as exc:
            raise ProviderUnavailable(f"Secondary request failed ({type(exc).__name__})") from None
        value = response.text
        if task == "extract":
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                value = None
        usage = response.usage_metadata
        return ModelResult(value, usage.prompt_token_count, usage.total_token_count - usage.prompt_token_count)


def configured(*, timeout=30):
    names = ("LLM_MODE", "LLM_PROVIDER", "BEDROCK_MODEL_ID", "BEDROCK_REGION", "AWS_PROFILE",
             "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK",
             "SECONDARY_MODEL", "SECONDARY_API_KEY")
    settings = environment(names)
    mode = settings.get("LLM_MODE", "mock")
    if mode == "mock":
        return Models()
    if mode not in {"record", "live"}:
        raise ProviderUnavailable("Invalid LLM_MODE")
    name = settings.get("LLM_PROVIDER", "bedrock")
    try:
        if name == "bedrock":
            import boto3
            from botocore.config import Config

            model = settings["BEDROCK_MODEL_ID"]
            session = boto3.Session(profile_name=settings.get("AWS_PROFILE"),
                                    aws_access_key_id=settings.get("AWS_ACCESS_KEY_ID"),
                                    aws_secret_access_key=settings.get("AWS_SECRET_ACCESS_KEY"),
                                    aws_session_token=settings.get("AWS_SESSION_TOKEN"))
            if token := settings.get("AWS_BEARER_TOKEN_BEDROCK"):
                # The SDK's bearer credential provider reads this standard environment setting.
                import os
                os.environ["AWS_BEARER_TOKEN_BEDROCK"] = token
            client = session.client("bedrock-runtime", region_name=settings.get("BEDROCK_REGION", "us-east-1"),
                                    config=Config(connect_timeout=timeout, read_timeout=timeout,
                                                  retries={"total_max_attempts": 1}))
            provider = Bedrock(model, client)
        elif name == "secondary":
            from google import genai
            provider = Secondary(settings["SECONDARY_MODEL"], genai.Client(
                api_key=settings["SECONDARY_API_KEY"], http_options={
                    "timeout": int(timeout * 1000), "retry_options": {"attempts": 1}}))
        else:
            raise ProviderUnavailable("Invalid LLM_PROVIDER")
    except KeyError as exc:
        raise ProviderUnavailable(f"Missing configuration setting {exc.args[0]}") from None
    except ImportError:
        raise ProviderUnavailable("Missing optional provider SDK; see requirements-live.txt") from None
    return Models(mode, provider)

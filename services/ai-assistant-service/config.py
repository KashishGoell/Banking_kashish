"""All tunables come from environment variables (see .env.example). Values here are the final, experiment-backed
defaults (docs/05-experiments.md); any of them can be overridden per environment."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    # Azure OpenAI (the only LLM provider)
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_openai_api_version: str = "2024-10-21"
    azure_openai_chat_deployment: str = "gpt-4.1-mini"
    azure_openai_embedding_deployment: str = "text-embedding-3-small"
    embedding_dim: int = 1536

    # Azure Blob Storage (the only document store)
    azure_storage_connection_string: str = ""
    azure_storage_container: str = "bank-policies"

    # Vector database
    qdrant_url: str = "http://qdrant:6333"
    qdrant_collection: str = "bank_policies"

    # RAG settings
    chunk_size_tokens: int = 600
    chunk_overlap_tokens: int = 80
    top_k: int = 4
    similarity_threshold: float = 0.40
    max_context_tokens: int = 3000

    # Generation settings (policy Q&A: factual -> low temperature)
    temperature: float = 0.1
    top_p: float = 1.0
    max_output_tokens: int = 500
    # Transaction explanation: slightly warmer for natural phrasing, facts still come from tool data
    explain_temperature: float = 0.3
    explain_max_output_tokens: int = 600

    # Input limits
    max_input_chars: int = 2000
    max_input_tokens: int = 500

    # Prompt template versions
    prompt_rag_version: str = "3.0"
    prompt_transactions_version: str = "1.0"

    # Reliability
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 3

    # Governance
    ai_rate_limit_per_minute: int = 10
    escalation_confidence: float = 0.5
    auto_ingest_on_upload: bool = True

    # Pricing (USD per 1M tokens) used for the cost estimate - set to your deployment's current Azure price
    price_input_per_1m: float = 0.40
    price_output_per_1m: float = 1.60
    price_embedding_per_1m: float = 0.02

    # Platform
    database_url: str = "postgresql://bank:bank@ai-db:5432/ai"
    account_service_url: str = "http://account-service:8000"
    transaction_service_url: str = "http://transaction-service:8000"
    rabbitmq_url: str = "amqp://guest:guest@rabbitmq:5672/"
    prompts_dir: str = "/app/prompts"

    @property
    def azure_configured(self) -> bool:
        return bool(self.azure_openai_endpoint and self.azure_openai_api_key and "<" not in self.azure_openai_api_key
                    and "your-resource" not in self.azure_openai_endpoint)

    @property
    def blob_configured(self) -> bool:
        cs = self.azure_storage_connection_string
        return bool(cs and "<" not in cs and "UseDevelopmentStorage" not in cs)


@lru_cache
def get_settings() -> Settings:
    return Settings()

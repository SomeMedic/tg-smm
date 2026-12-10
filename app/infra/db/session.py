from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


def create_database(url: str):
    engine = create_async_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=5)
    return engine, async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

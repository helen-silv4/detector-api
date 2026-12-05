"""Configuração da conexão com o PostgreSQL (SQLAlchemy).

Lê a URL de conexão da variável de ambiente DATABASE_URL, definida no arquivo
.env (que não é enviado ao repositório), e cria o engine, a fábrica de sessões
e a classe base dos modelos.

Attributes:
    DATABASE_URL (str | None): URL de conexão, por exemplo
        ``postgresql://usuario:senha@localhost:5432/detector``.
    engine (sqlalchemy.engine.Engine): engine compartilhado pela API.
    SessionLocal (sqlalchemy.orm.sessionmaker): fábrica de sessões, sem
        autocommit nem autoflush.
    Base: classe base declarativa dos modelos de models.py.

Note:
    Sem DATABASE_URL a importação deste módulo falha. O banco precisa ter a
    extensão PostGIS habilitada (``CREATE EXTENSION postgis;``) para a
    verificação de recorrência de crud.py.
"""

import os
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(DATABASE_URL)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """Fornece uma sessão do banco por requisição (dependência do FastAPI).

    Usada com ``Depends(get_db)`` nas rotas. A sessão é fechada ao fim da
    requisição, mesmo que a rota gere exceção.

    Yields:
        sqlalchemy.orm.Session: sessão ativa, ligada ao engine do módulo.

    Example:
        >>> @app.get("/deteccao/listar")
        ... def listar(db: Session = Depends(get_db)):
        ...     return db.query(Deteccao).all()
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from travel.core.database import session

DatabaseSession = Annotated[Session, Depends(session)]

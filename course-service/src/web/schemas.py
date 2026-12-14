from pydantic import BaseModel, ConfigDict

class BaseSchemaModel(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
        validate_assignment=True, # We cannot guarantee that we(user) make(s) correct assignment?
        populate_by_name=True     # Есть alias(userId), а есть name(user_id)
    )
    
class ServiceInfo(BaseSchemaModel):
    healthy: bool = True
    
"""Errores comunes de los conectores de chat."""


class ChatConectorError(RuntimeError):
    pass


class SinCredencialesChatError(ChatConectorError):
    """La plataforma no está configurada en este PC (Contraseñas…)."""

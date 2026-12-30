"""Ninguna prueba toca lo de verdad: ni el gestor de credenciales del sistema ni Foundry.

Una prueba llama a `logout`, que borra el token recordado: pasar la suite dejaba sin sesión a quien
desarrolla (FV-21). Y el cliente, si no se le pone un doble, apunta a producción."""

import os

os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
os.environ["FOUNDRY_API_BASE"] = "https://foundry.invalid/api/v1"

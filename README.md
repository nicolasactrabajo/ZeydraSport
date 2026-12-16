# ZeydraSport

Plataforma web desarrollada con **Python y Flask** para centralizar clubes deportivos locales, talleres, eventos y planes de mentoría, con integración de **Firebase / Firestore**, **Mercado Pago** y persistencia local en **SQLite**.

## Funcionalidades principales
- Gestión de clubes deportivos, espacios, actividades y banners promocionales.
- Flujo de postulaciones, solicitudes, mensajería directa y foros.
- Contratación de planes de mentoría y programación de sesiones post-pago mediante Mercado Pago.
- Panel administrativo y seguimiento operativo.

## Stack tecnológico
- **Backend:** Python, Flask
- **Frontend:** HTML5, CSS3, JavaScript, Tailwind CSS
- **Autenticación y datos:** Firebase / Firestore, SQLite
- **Pagos:** Mercado Pago

## Ejecución local
1. Clona el repositorio:
   git clone https://github.com/nicolasactrabajo/ZeydraSport.git
   cd ZeydraSport
2. Crea y activa un entorno virtual e instala las dependencias:
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
3. Copia .env.example a .env y configura tus variables de entorno y credenciales de Firebase (no subas .env ni serviceAccountKey.json).
4. Inicia el servidor:
   python app.py

## Pruebas
pytest

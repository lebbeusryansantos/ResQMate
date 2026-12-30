# ResQMate 🤝

**ResQMate** is a comprehensive disaster relief and community assistance platform designed to streamline the process of requesting, tracking, and distributing aid during crises.

## 🚀 Features

* **Role-Based Access Control (RBAC):** Dedicated interfaces and permissions for Community Users, Staff, and Administrators.
* **Assistance Request System:** Users can request specific aid categories (Food, Water, Shelter, Medicine, General) with location-based scoping.
* **Strict Security Architecture:** Enforces a persistent, server-side 3-attempt login lockout to prevent unauthorized access and brute-force attacks.
* **Interactive Dashboards:** Live tracking of request statuses (Pending, Approved, Dispatched, Resolved) with empty-state UI handling.
* **Cloud-Native Deployment:** Fully decoupled architecture using serverless frontends and cloud-hosted database infrastructure.

## 💻 Tech Stack

* **Frontend:** HTML5, CSS3, JavaScript (Deployed via Vercel)
* **Backend:** Python, FastAPI (Deployed via Render)
* **Database:** MySQL hosted on Aiven Cloud
* **Version Control:** GitHub

## ⚙️ Environment Variables

To run this project locally or deploy it to a cloud provider, you must configure the following required environment variables in a `.env` file (or in your hosting provider's environment settings):

```env
DATABASE_URL=mysql+pymysql://<username>:<password>@<host>:<port>/<database_name>
JWT_SECRET=<your-randomly-generated-secret-at-least-32-bytes>
```

* **`DATABASE_URL`**: Database connection string (MySQL in production, or SQLite for isolated local development).
* **`JWT_SECRET`** *(required)*: Cryptographic signing key for HS256 JWT authentication. Must be at least **32 bytes** of high-entropy random secret material; the backend will refuse to start if `JWT_SECRET` is missing, blank, weak, or shorter than 32 bytes.

Generate a secure random `JWT_SECRET` locally with Python:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```


## 🛠️ Local Setup & Installation

### 1. Clone the Repository

```bash
git clone https://github.com/lebbeusryansantos/ResQMate.git
cd ResQMate
```

### 2. Set Up the Python Virtual Environment

```bash
python -m venv venv
```

**Activate the virtual environment:**

```bash
# Windows
venv\Scripts\activate

# macOS / Linux
source venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

### 4. Start the FastAPI Server

```bash
uvicorn backend.main:app --reload
```

### 5. Launch the Frontend

Open `frontend/customer/login.html` using Live Server or your preferred local development server.

## 🛡️ Security Notes

This system includes a strict 3-attempt lockout mechanism. If a user inputs incorrect credentials three consecutive times, the account is locked at the database level for a 3-minute cooling-off period.

Administrators can manually reset an active lockout by clearing **both** lockout columns in the `users` table (`locked_until = NULL` and `failed_login_attempts = 0`). Clearing only `locked_until` leaves `failed_login_attempts` at the threshold, which would re-lock the account immediately on the next incorrect password attempt.

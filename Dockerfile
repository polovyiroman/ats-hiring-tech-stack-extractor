FROM apify/actor-python:3.12

# Копіюємо лише залежності для кешування Docker-шару
COPY --chown=myuser:myuser requirements.txt ./

# Встановлюємо залежності без зайвого кешу (Playwright/Chromium не потрібні)
RUN echo "Python version:" \
    && python --version \
    && echo "Pip version:" \
    && pip --version \
    && echo "Installing dependencies:" \
    && pip install --no-cache-dir -r requirements.txt \
    && echo "All installed Python packages:" \
    && pip freeze

# Копіюємо вихідний код актора
COPY --chown=myuser:myuser . ./

# Компілюємо байткод для швидшого холодного старту
RUN python3 -m compileall -q src/

# Запускаємо актор як модуль
CMD ["python3", "-m", "src"]

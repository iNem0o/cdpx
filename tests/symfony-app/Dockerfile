FROM composer:2@sha256:5b2137f112f939a92788ceb5e55f54859d9dbf467a44037cf7760bdda949f365

WORKDIR /app
COPY composer.json composer.lock ./
RUN composer install --no-interaction --prefer-dist --no-progress

COPY public ./public
COPY src ./src
COPY templates ./templates
RUN mkdir -p var && chmod -R 777 var

# Important: the http-client-* scenarios call the app itself. A single
# php -S worker would deadlock.
ENV PHP_CLI_SERVER_WORKERS=8

EXPOSE 8000
CMD ["php", "-S", "0.0.0.0:8000", "-t", "public", "public/index.php"]

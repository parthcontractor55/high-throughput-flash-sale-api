package com.flashsale.runner;

import com.flashsale.entity.Product; // Adjust to your product entity package
import com.flashsale.repository.ProductRepository; // Adjust to your JPA repository package
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.CommandLineRunner;
import org.springframework.data.redis.core.RedisTemplate;
import org.springframework.stereotype.Component;

import java.util.List;

@Component
public class StockPreloader implements CommandLineRunner {

    private static final Logger log = LoggerFactory.getLogger(StockPreloader.class);
    
    // Define a clean namespace prefix for your Redis stock keys
    private static final String STOCK_KEY_PREFIX = "product:stock:";

    private final ProductRepository productRepository;
    private final RedisTemplate<String, Object> redisTemplate;

    public StockPreloader(ProductRepository productRepository, RedisTemplate<String, Object> redisTemplate) {
        this.productRepository = productRepository;
        this.redisTemplate = redisTemplate;
    }

    @Override
    public void run(String... args) {
        log.info("Starting flash sale stock pre-loading into Redis cache...");

        try {
            // 1. Fetch all products from PostgreSQL database
            List<Product> products = productRepository.findAll();

            if (products.isEmpty()) {
                log.warn("No products found in the database to pre-load.");
                return;
            }

            int loadedCount = 0;
            for (Product product : products) {
                String redisKey = STOCK_KEY_PREFIX + product.getId();
                
                // 2. Use setIfAbsent (SETNX) to avoid overwriting active inventory 
                // if the application restarts during an ongoing or active flash sale.
                Boolean isSet = redisTemplate.opsForValue().setIfAbsent(redisKey, product.getStockQuantity());
                
                if (Boolean.TRUE.equals(isSet)) {
                    loadedCount++;
                } else {
                    log.debug("Stock key {} already exists in Redis. Skipping pre-load overwrite.", redisKey);
                }
            }

            log.info("Stock pre-loading complete. Successfully loaded {} products into Redis.", loadedCount);

        } catch (Exception e) {
            log.error("Failed to pre-load stock into Redis cache during startup: {}", e.getMessage(), e);
            // Depending on enterprise requirements, you might want to throw a runtime exception 
            // here to fail-fast if cache warming is strictly mandatory for app boot.
        }
    }
}
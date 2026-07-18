package com.flashsale.api.service;

import com.flashsale.api.model.Order;
import com.flashsale.api.model.Product;
import com.flashsale.api.repository.OrderRepository;
import com.flashsale.api.repository.ProductRepository;
import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.Mockito;
import org.mockito.junit.jupiter.MockitoExtension;

import java.util.Optional;

@ExtendWith(MockitoExtension.class)
public class OrderServiceTest {

    @Mock
    private OrderRepository orderRepository; // Mockito automatically creates this fake repo

    @Mock
    private ProductRepository productRepository; // Mockito automatically creates this fake repo

    @InjectMocks
    private OrderService orderService; // Mockito automatically injects the two mocks above into here

    @Test
    public void createOrder_Success(){
        Product product = new Product(1L,"phone",1500.00,10);

        Mockito.when(productRepository.findById(1L))
                .thenReturn(Optional.of(product));

        Mockito.when(orderRepository.save(Mockito.any(Order.class)))
                .thenAnswer(invocation -> invocation.getArgument(0));

        Order order = orderService.createOrder(1L,1L,2);

        Assertions.assertNotNull(order);
        Assertions.assertEquals(1L, order.getUserId());
        Assertions.assertEquals(1L, order.getProductId());
        Assertions.assertEquals(2, order.getQuantity());
        Assertions.assertEquals("COMPLETED", order.getStatus());

        // Verify repository interactions happened exactly once
        Mockito.verify(productRepository, Mockito.times(1)).save(product);
        Mockito.verify(orderRepository, Mockito.times(1)).save(Mockito.any(Order.class));

    }

    @Test
    public void createOrder_OutOfStock() {
        // 1. Arrange
        Product product = new Product(1L, "phone", 1500.00, 0); // 0 stock
        Mockito.when(productRepository.findById(1L))
                .thenReturn(java.util.Optional.of(product));

        // 2. Act & Assert (Verify that the exception is thrown)
        org.junit.jupiter.api.Assertions.assertThrows(RuntimeException.class, () -> {
            orderService.createOrder(1L, 1L, 1); // Trying to buy 1 item when stock is 0
        });

        // 3. Assert (Verify that save was NEVER called because it crashed early)
        Mockito.verify(orderRepository, Mockito.times(0)).save(Mockito.any(Order.class));
    }
}

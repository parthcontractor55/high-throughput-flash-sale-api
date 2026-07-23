package com.flashsale.api.controller;

import com.fasterxml.jackson.databind.ObjectMapper; // ✅ Fixed
import com.flashsale.api.dto.CreateOrderRequest;
import com.flashsale.api.exception.GlobalExceptionHandler;
import com.flashsale.api.exception.OutOfStockException;
import com.flashsale.api.exception.ResourceNotFoundException;
import com.flashsale.api.service.OrderService;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest; // ✅ Fixed
import org.springframework.boot.test.mock.mockito.MockBean;
import org.springframework.http.MediaType;
//import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;
@WebMvcTest({OrderController.class, GlobalExceptionHandler.class})
public class OrderControllerTest {

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private ObjectMapper objectMapper;

    @MockBean
    private OrderService orderService;

    @Test
    void createOrder_WhenQuantityIsInvalid_ShouldReturn400() throws Exception{
        CreateOrderRequest request = new CreateOrderRequest(1L,100L,0);

        mockMvc.perform(post("/api/orders")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(request)))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.quantity").value("Quantity must be at least 1"));


    }

    @Test
    void createOrder_WhenProductNotFound_ShouldReturn404() throws Exception{
        CreateOrderRequest request = new CreateOrderRequest(1L, 999L, 1);

        when(orderService.createOrder(1L, 999L, 1))
                .thenThrow(new ResourceNotFoundException("Product not found with ID: 999"));

        mockMvc.perform(post("/api/orders")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(request)))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.status").value(404))
                .andExpect(jsonPath("$.message").value("Product not found with ID: 999"));
    }

    @Test
    void createOrder_WhenOutOfStock_ShouldReturn400() throws Exception{
        CreateOrderRequest request =  new CreateOrderRequest(1L, 999L, 1);

        when(orderService.createOrder(1L, 999L, 1))
                .thenThrow(new OutOfStockException("Product is out of stock ID: 999"));

        mockMvc.perform(post("/api/orders")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(request)))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.status").value(400))
                .andExpect(jsonPath("$.message").value("Product is out of stock ID: 999"));
    }

}
